"""Esconde credenciais que aparecem no meio de textos e das respostas do OBS.

O endereço de uma câmera IP costuma levar usuário e senha (`rtsp://usuario:senha@192.0.2.9/...`) e fica nas
configurações da fonte. Sem isto, ele iria para o painel, para os agentes de IA, para a auditoria e para os logs.
"""

from __future__ import annotations

import re
from typing import Any

HIDDEN = "(oculto)"

# Endereços de streaming: a credencial pode estar antes do host, no caminho (chave RTMP) ou nos parâmetros (SRT).
_STREAM_URL = re.compile(r"\b(rtsps?|rtmp[a-z]*|srt|rtp|udp|rist|mms)://(\S+)", re.IGNORECASE)
# Senha de câmera pode ter @ e até barra: com "usuario:" na frente, vale o último @ do endereço.
_HTTP_USERINFO = re.compile(r"\b(https?)://(?:[^\s/@]*:\S*|[^\s/?#]*)@", re.IGNORECASE)
_SECRET_PARAM = re.compile(
    r"\b((?:senha|password|passwd|pass|pwd|passphrase|token|secret|streamkey|streamid|apikey|api_key|sig|signature)=)[^&;\s]+",
    re.IGNORECASE,
)
# Links do próprio sistema que valem sem login (enviar arquivo, ver arte e avisar a música).
_OWN_LINK = re.compile(r"(/(?:enviar|ver-arte|musica)/)[A-Za-z0-9_-]{20,}")
_HOST = re.compile(r"^(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:]+\])(?::\d+)?$")


def _mask_stream(match: re.Match[str]) -> str:
    scheme, rest = match.group(1), match.group(2)
    after_user = rest.rsplit("@", 1)[-1]
    host = re.split(r"[/?#]", after_user, maxsplit=1)[0]
    if not _HOST.match(host):
        return f"{scheme}://{HIDDEN}"
    return f"{scheme}://{host}" if rest == host else f"{scheme}://{host}/{HIDDEN}"


def mask_credentials(text: str, *, own_links: bool = True) -> str:
    """Devolve o texto sem usuário, senha, chave ou caminho de endereços de streaming.

    `own_links=False` deixa os links temporários do sistema: é o caso da resposta a quem acabou de pedir um."""
    if not text:
        return text
    if own_links:
        text = _OWN_LINK.sub(lambda m: m.group(1) + HIDDEN, text)
    if "://" not in text and "=" not in text:
        return text
    text = _STREAM_URL.sub(_mask_stream, text)
    text = _HTTP_USERINFO.sub(lambda m: f"{m.group(1)}://{HIDDEN}@", text)
    return _SECRET_PARAM.sub(lambda m: m.group(1) + HIDDEN, text)


# Campos das configurações de fontes e filtros que guardam segredo, qualquer que seja o valor.
_SECRET_KEYS = {"key", "stream_key", "streamkey", "password", "passphrase", "passwd", "bearer_token", "token", "secret", "senha",
                "endereco_da_camera"}


def mask_data(value: Any, *, own_links: bool = True) -> Any:
    """O mesmo que `mask_credentials`, para dicionários e listas inteiros (respostas do OBS)."""
    if isinstance(value, dict):
        return {k: HIDDEN if v and str(k).lower() in _SECRET_KEYS else mask_data(v, own_links=own_links)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask_data(v, own_links=own_links) for v in value]
    return mask_credentials(value, own_links=own_links) if isinstance(value, str) else value


def has_hidden(value: Any) -> bool:
    """Diz se o valor carrega um `(oculto)` nosso: gravar isso de volta no OBS apagaria a senha de verdade."""
    if isinstance(value, dict):
        return any(has_hidden(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(has_hidden(v) for v in value)
    return isinstance(value, str) and HIDDEN in value
