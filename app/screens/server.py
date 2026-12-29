"""Entrega as telas ao OBS em http://telas.localhost:<porta>/<número>.

O HTML das telas é escrito por agentes e por pessoas de fora: tratado como de um estranho. Por isso ele fica num endereço
só dele, que o navegador separa do painel, e a página não consegue falar com mais ninguém: nem com o painel, nem com o
OBS, nem com sites que não estejam liberados. Só este PC é atendido, e nunca um pedido que chegou pela internet.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import segno
from starlette.applications import Starlette
from starlette.requests import HTTPConnection, Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from app.arts import service as arts
from app.db.models import Screen
from app.screens import icons, live, service
from app.sponsors import service as sponsors

if TYPE_CHECKING:
    from app.services import Services

SCRIPT = Path(__file__).parent / "static" / "vivo.js"
THIS_PC = {"127.0.0.1", "::1"}
PROXY_HEADERS = ("cf-connecting-ip", "cf-ray", "x-forwarded-for", "forwarded")  # o pedido veio pelo túnel
FRESH = {"Cache-Control": "no-store"}
MAX_QR = 500
MAX_PROBLEM = 400


def content_policy() -> str:
    """O que uma tela pode carregar: ela mesma, a biblioteca de artes, as letras do Google e os sites liberados."""
    sites = " ".join(service.settings_store.screens().sites)
    styles, fonts = service.FONT_SITES
    rules = {
        "default-src": "'none'", "script-src": f"'self' 'unsafe-inline' {sites}",
        "style-src": f"'self' 'unsafe-inline' {styles} {sites}", "font-src": f"'self' data: {fonts} {sites}",
        "img-src": f"'self' data: blob: {sites}", "media-src": f"'self' data: blob: {sites}",
        "connect-src": f"'self' {sites}", "frame-src": sites or "'none'", "form-action": "'none'", "base-uri": "'none'",
        "frame-ancestors": "'none'",
    }
    return "; ".join(f"{name} {value.strip()}" for name, value in rules.items())


class OnlyThisPc:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = HTTPConnection(scope)
        local = request.client is not None and request.client.host in THIS_PC
        if local and not any(name in request.headers for name in PROXY_HEADERS):
            await self.app(scope, receive, send)
        else:
            await PlainTextResponse("Não encontrado", 404)(scope, receive, send)


def build(services: Services) -> ASGIApp:
    def _screen(request: Request) -> Screen | None:
        number = request.query_params.get("tela", "")
        return service.get(int(number)) if number.isdecimal() and len(number) < 10 else None

    async def page(request: Request) -> Response:
        screen = service.get(request.path_params["screen_id"])
        if screen is None or not screen.version:
            return PlainTextResponse("Esta tela não existe mais.", 404)
        return Response(service.page(screen, live.data(services, screen)), media_type="text/html",
                        headers={**FRESH, "Content-Security-Policy": content_policy()})

    async def script(_request: Request) -> Response:
        return FileResponse(SCRIPT, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    async def data(request: Request) -> Response:
        screen = _screen(request)
        if screen is None:
            return JSONResponse({"detail": "tela não encontrada"}, 404)
        services.screens.heard(screen, version=request.query_params.get("v", ""),
                               visible=request.query_params.get("visivel") == "1")
        # sem espaços sobrando e em ordem fixa: a página compara o texto para saber se algo mudou
        return Response(json.dumps(live.data(services, screen), ensure_ascii=False, separators=(",", ":")),
                        media_type="application/json", headers=FRESH)

    async def problem(request: Request) -> Response:
        if screen := _screen(request):
            text = (await request.body())[:MAX_PROBLEM * 4].decode("utf-8", "replace")[:MAX_PROBLEM]
            services.screens.complained(screen, text, version=request.query_params.get("v", ""))
        return Response(status_code=204)

    def _file(path: str) -> Response:
        found = arts.safe_file(path) if path else None
        return FileResponse(found, headers={"Cache-Control": "no-cache"}) if found else PlainTextResponse("", 404)

    async def art(request: Request) -> Response:
        try:
            return _file(arts.get_art(request.path_params["art_id"]).file_path)
        except arts.ArtError:
            return PlainTextResponse("", 404)

    async def sponsor(request: Request) -> Response:
        found = sponsors.get_sponsor(request.path_params["sponsor_id"])
        if found is None:
            return PlainTextResponse("", 404)
        return _file(found.logo_path if request.path_params["what"] == "logo" else found.file_path)

    async def icon(request: Request) -> Response:
        drawing = icons.icon(request.path_params["name"])
        return Response(drawing, media_type="image/svg+xml") if drawing else PlainTextResponse("", 404)

    async def qr(request: Request) -> Response:
        text = request.query_params.get("d", "")
        if not 0 < len(text) <= MAX_QR:
            return PlainTextResponse("", 404)
        drawing = segno.make(text, micro=False, error="m").svg_inline(border=2, dark="#000", light="#fff", omitsize=True)
        return Response(drawing.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1), media_type="image/svg+xml")

    return OnlyThisPc(Starlette(routes=[
        Route("/{screen_id:int}", page),
        Route("/vivo.js", script),
        Route("/dados", data),
        Route("/defeito", problem, methods=["POST"]),
        Route("/midia/{art_id:int}", art),
        Route("/patrocinador/{sponsor_id:int}/{what}", sponsor),
        Route("/icone/{name}.svg", icon),
        Route("/qr", qr),
    ]))
