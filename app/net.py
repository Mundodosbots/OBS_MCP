"""Download de links informados por usuários e agentes, sem alcançar a rede interna.

Sem esta trava, um link para um endereço interno faria o próprio servidor abrir páginas e equipamentos da rede
local em nome de quem mandou o link. Por isso: só http/https nas portas 80/443, só endereços públicos, e a conexão
vai para o IP que foi conferido (cada redirecionamento é conferido de novo).
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket

import httpx

MAX_REDIRECTS = 5
CONNECT_TIMEOUT_S = 8
USER_AGENT = "obs-agente/1.0"


class DownloadError(Exception):
    """Mensagem amigável (pt-BR)."""


def is_public_ip(value: str) -> bool:
    ip = ipaddress.ip_address(value)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public_ip(str(ip.ipv4_mapped))
        if ip.sixtofour is not None or ip.teredo is not None or ip in ipaddress.ip_network("64:ff9b::/96"):
            return False
    return ip.is_global and not ip.is_multicast


async def resolve_host(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


async def _public_addresses(url: httpx.URL) -> list[str]:
    if url.scheme not in ("http", "https") or not url.host:
        raise DownloadError("O link precisa começar com http:// ou https://.")
    if url.userinfo:
        raise DownloadError("Links com usuário e senha não são aceitos.")
    port = url.port or (443 if url.scheme == "https" else 80)
    if port not in (80, 443):
        raise DownloadError("Só são aceitos links nas portas padrão da internet (80 e 443).")
    try:
        addresses = await resolve_host(url.raw_host.decode("ascii").strip("[]"), port)
    except (OSError, UnicodeError) as exc:
        raise DownloadError(f"Não encontrei o endereço '{url.host}'.") from exc
    if not addresses or not all(is_public_ip(a) for a in addresses):
        raise DownloadError("Esse link aponta para a rede interna. Só são aceitos links públicos da internet.")
    return sorted(addresses, key=lambda a: ":" in a)  # IPv4 antes: em muita internet daqui o IPv6 existe e não funciona


async def _open(client: httpx.AsyncClient, url: httpx.URL) -> httpx.Response:
    """Abre o link num dos IPs conferidos. Se um não atender, tenta o seguinte."""
    error: Exception | None = None
    for address in await _public_addresses(url):
        request = client.build_request("GET", url.copy_with(host=address), headers={"Host": url.netloc.decode("ascii")},
                                       extensions={"sni_hostname": url.raw_host.decode("ascii")})
        try:
            return await client.send(request, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            error = exc
    raise DownloadError("O site não respondeu.") from error


async def fetch_public(url: str, *, max_bytes: int, timeout_s: float = 20.0, total_timeout_s: float = 50.0,
                       transport: httpx.AsyncBaseTransport | None = None) -> bytes:
    """Baixa um link público e devolve o conteúdo (até `max_bytes`)."""
    try:
        async with asyncio.timeout(total_timeout_s):
            return await _fetch(url, max_bytes, timeout_s, transport)
    except TimeoutError as exc:
        raise DownloadError("O download demorou demais.") from exc


async def _fetch(url: str, max_bytes: int, timeout_s: float, transport: httpx.AsyncBaseTransport | None) -> bytes:
    try:
        current = httpx.URL(url.strip())
    except httpx.InvalidURL as exc:
        raise DownloadError("Link inválido.") from exc
    # trust_env=False: um proxy do sistema resolveria o nome por conta própria e furaria a conferência do IP.
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_s, connect=CONNECT_TIMEOUT_S), follow_redirects=False,
                                 trust_env=False, transport=transport, headers={"User-Agent": USER_AGENT}) as client:
        for _ in range(MAX_REDIRECTS + 1):
            try:
                response = await _open(client, current)
                try:
                    if response.is_redirect:
                        current = current.join(response.headers["location"])
                        continue
                    if response.status_code != 200:
                        raise DownloadError(f"O site respondeu com erro {response.status_code}.")
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            raise DownloadError(f"Arquivo grande demais (máximo {max_bytes // (1024 * 1024)} MB).")
                        chunks.append(chunk)
                    return b"".join(chunks)
                finally:
                    await response.aclose()
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                raise DownloadError(f"Não consegui baixar o link ({exc.__class__.__name__}).") from exc
    raise DownloadError("O link redireciona vezes demais.")
