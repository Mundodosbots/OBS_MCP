"""Endereço por onde o programa que toca as músicas avisa qual começou. Sem login: vale o código que está no link."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from app import settings_store
from app.ratelimit import RateLimiter
from app.screens import song
from app.screens.song import Song
from app.services import get_services
from app.web.deps import client_ip

router = APIRouter()

HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_limiter = RateLimiter(60, 60)
_TITLE, _ARTIST, _LINE = ("titulo", "title"), ("artista", "artist"), ("texto", "text", "musica", "song")


def _told(fields: dict[str, str]) -> Song | None:
    def value(names: tuple[str, ...]) -> str:
        return next((" ".join(fields[name].split())[:200] for name in names if fields.get(name)), "")

    title = value(_TITLE)
    return Song(title, value(_ARTIST)) if title else song.from_line(value(_LINE))


@router.api_route("/musica/{code}", methods=["GET", "POST"])
async def told(code: str, request: Request) -> Response:
    """Aceita `?titulo=...&artista=...`, `?texto=Artista - Música`, formulário, JSON, XML ou uma linha de texto. Vazio: não está
    tocando música."""
    if not _limiter.allow(client_ip(request)):
        return JSONResponse({"erro": "Muitos avisos. Espere um minuto."}, 429, HEADERS)
    if not song.code_ok(code, settings_store.song()):
        return JSONResponse({"erro": "Este link não vale mais. Peça um novo."}, 404, HEADERS)
    fields, body = dict(request.query_params), b""
    if request.method == "POST":
        if request.headers.get("content-type", "").startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            fields |= {key: value for key, value in (await request.form()).items() if isinstance(value, str)}
        else:
            body = (await request.body())[:song.MAX_BYTES]
    playing = _told(fields) or (song.parse(song.decode(body)) if body else None)
    get_services().song.tell(playing)
    return JSONResponse({"ok": True, "titulo": playing.title if playing else None,
                         "artista": playing.artist if playing else None}, headers=HEADERS)
