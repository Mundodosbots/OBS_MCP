"""Nome da música que está tocando, vindo de onde a rádio escolher.

Origens: um texto que o programa de músicas grava, a página de estado do servidor de áudio (Icecast, Shoutcast ou o próprio
áudio com o nome embutido), outro sistema avisando por um link com código, ou alguém dizendo pelo chat.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from typing import Any

import httpx

from app import settings_store
from app.auth.secrets_util import new_token, safe_equals, sha256_hex
from app.net import USER_AGENT, is_public_ip, resolve_host
from app.obs.resolver import fold
from app.settings_store import SongConfig
from app.timeutil import now_utc

log = logging.getLogger(__name__)

EVERY_S = 5.0
MAX_BYTES = 64 * 1024
FILE_TYPES = {".txt", ".xml", ".json", ".html", ".htm", ".csv"}
_TITLE = ("songtitle", "title", "titulo", "musica", "song", "streamtitle", "track")
_ARTIST = ("artist", "artista", "interprete", "cantor", "performer")


@dataclass(frozen=True)
class Song:
    title: str
    artist: str = ""
    since: datetime | None = None
    seen: datetime | None = None


class SongError(Exception):
    """Mensagem amigável (pt-BR)."""


# ---------------------------------------------------------------------- leitura
def decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _tidy(text: str) -> str:
    return " ".join(unescape(text).split())[:200]


def from_line(line: str) -> Song | None:
    """`Artista - Música`, o jeito que quase todo programa escreve."""
    line = _tidy(line)
    artist, dash, title = line.partition(" - ")
    if dash and title.strip():
        return Song(title.strip(), artist.strip())
    return Song(line) if line else None


def _pick(data: Any, names: tuple[str, ...]) -> str:
    """O primeiro destes campos que tiver texto, em qualquer altura do JSON."""
    if isinstance(data, dict):
        lowered = {str(key).lower(): value for key, value in data.items()}
        for name in names:
            if isinstance(lowered.get(name), str) and lowered[name].strip():
                return lowered[name]
    for value in data.values() if isinstance(data, dict) else data if isinstance(data, list) else ():
        if isinstance(value, (dict, list)) and (found := _pick(value, names)):
            return found
    return ""


def _tag(text: str, names: tuple[str, ...]) -> str:
    match = re.search(rf"<({'|'.join(names)})\b[^>]*>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</\1>", text, re.IGNORECASE | re.DOTALL)
    return match[2] if match else ""


def parse(text: str) -> Song | None:
    """Entende JSON, XML, a página 7.html do Shoutcast ou uma linha de texto."""
    text = text.strip()
    if text[:1] in ("{", "["):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if data is not None:
            title, artist = _pick(data, _TITLE), _pick(data, _ARTIST)
            return Song(_tidy(title), _tidy(artist)) if artist and title else from_line(title)
    if shoutcast := re.search(r"<body>\s*(?:[^,<]*,){6}([^<]*)", text, re.IGNORECASE):
        return from_line(shoutcast[1])
    if text.startswith("<"):
        title, artist = _tag(text, _TITLE), _tag(text, _ARTIST)
        return Song(_tidy(title), _tidy(artist)) if artist and title else from_line(title)
    return from_line(next((line for line in text.splitlines() if line.strip()), ""))


def read_file(path: str) -> Song | None:
    file = Path(path)
    if file.suffix.lower() not in FILE_TYPES:
        raise SongError("o arquivo da música precisa ser de texto (.txt, .xml, .json, .html ou .csv)")
    try:
        with file.open("rb") as content:
            return parse(decode(content.read(MAX_BYTES)))
    except OSError as exc:
        raise SongError(f"não consegui ler o arquivo da música: {file.name}") from exc


async def read_address(url: str, *, local: bool, transport: httpx.AsyncBaseTransport | None = None) -> Song | None:
    """Lê a página de estado ou, se o endereço for o do próprio áudio, o nome que vem no meio dele."""
    parsed = httpx.URL(url)
    if parsed.scheme not in ("http", "https") or not parsed.host or parsed.userinfo:
        raise SongError("o endereço da música precisa começar com http:// ou https://, sem usuário e senha")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        found = sorted(await resolve_host(parsed.host, port), key=lambda ip: ":" in ip)
        if not local and not all(is_public_ip(ip) for ip in found):
            raise SongError("esse endereço é da rede interna: só o superadmin pode escolher")
        # vai para o IP conferido: o nome poderia responder outro na segunda vez
        async with httpx.AsyncClient(timeout=8, trust_env=False, transport=transport, follow_redirects=False,
                                     headers={"User-Agent": USER_AGENT, "Icy-MetaData": "1"}) as client, \
                client.stream("GET", parsed.copy_with(host=found[0]), headers={"Host": parsed.netloc.decode("ascii")},
                              extensions={"sni_hostname": parsed.host}) as response:
            if response.status_code != 200:
                raise SongError(f"o endereço da música respondeu com erro {response.status_code}")
            every = int(response.headers.get("icy-metaint", "0") or 0)
            wanted = every + 1 + 255 * 16 if 0 < every <= MAX_BYTES else MAX_BYTES
            data = b""
            async for chunk in response.aiter_bytes():
                data += chunk
                if len(data) >= wanted:
                    break
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, IndexError) as exc:
        raise SongError("o endereço da música não respondeu") from exc
    if every:
        size = data[every] * 16 if len(data) > every else 0
        title = re.search(rb"StreamTitle='(.*?)';", data[every + 1:every + 1 + size], re.DOTALL)
        return from_line(decode(title[1])) if title else None
    if response.headers.get("content-type", "").startswith("audio/"):
        raise SongError("esse áudio não traz o nome da música")
    return parse(decode(data))


# ---------------------------------------------------------------------- serviço
class SongWatcher:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.error = ""
        self._song: Song | None = None
        self._transport = transport

    def current(self) -> Song | None:
        """A música, se a notícia dela ainda for recente."""
        cfg, song = settings_store.song(), self._song
        if cfg.origem == "desligada" or song is None or song.seen is None:
            return None
        if now_utc() - song.seen > timedelta(minutes=cfg.validade_min):
            return None
        words = fold(f"{song.artist} {song.title}")
        return None if any(fold(word) in words for word in cfg.ignorar if word.strip()) else song

    def tell(self, song: Song | None) -> None:
        """Alguém disse qual é a música agora (None: nenhuma)."""
        now = now_utc()
        old = self._song
        same = song and old and (song.title, song.artist) == (old.title, old.artist)
        self._song = replace(song, since=old.since if same else now, seen=now) if song else None

    async def look(self) -> None:
        """Consulta a origem uma vez. Um arquivo que não muda continua valendo: a música é longa."""
        cfg = settings_store.song()
        if cfg.origem not in ("arquivo", "endereco"):
            self.error = ""
            return
        try:
            if cfg.origem == "arquivo":
                song = await asyncio.to_thread(read_file, cfg.arquivo)
            else:
                song = await read_address(cfg.endereco, local=cfg.rede_local, transport=self._transport)
            self.error = ""
            self.tell(song)
        except SongError as exc:
            if self.error != str(exc):
                log.warning("Música: %s", exc)
            self.error = str(exc)

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.look()
            except Exception:  # noqa: BLE001
                log.exception("Erro inesperado ao ver a música")
            try:
                await asyncio.wait_for(stop.wait(), EVERY_S if settings_store.song().origem == "arquivo" else 3 * EVERY_S)
            except TimeoutError:
                pass


def new_code() -> tuple[str, str]:
    """Código do link por onde outro sistema avisa a música, e o que fica guardado dele."""
    raw = new_token(nbytes=18)
    return raw, sha256_hex(raw)


def code_ok(raw: str, cfg: SongConfig) -> bool:
    return cfg.origem == "envio" and bool(cfg.codigo) and safe_equals(sha256_hex(raw), cfg.codigo)
