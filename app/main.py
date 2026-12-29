"""Aplicação web: painel, servidor MCP e OAuth num processo só."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from starlette.exceptions import HTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.routing import Host, Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import __version__, settings_store
from app.auth.oauth.routes import router as oauth_router
from app.auth.permissions import PERMISSIONS
from app.backup import upgrade_database
from app.config import Settings, get_settings
from app.db.models import User
from app.db.session import db_session, init_engine
from app.logging_setup import setup_logging
from app.mcp.server import build_mcp
from app.screens import server as screens_server
from app.screens.service import HOST as SCREENS_HOST
from app.services import Services, set_services
from app.timeutil import now_local
from app.web.deps import STATIC_DIR, Forbidden, LoginRequired, load_principal, login_url, render
from app.web.routes import admin, artes, auth, automacao, conteudo, controle, gc, musica, painel, sistema, telas

log = logging.getLogger(__name__)

MAX_BODY = 2 * 1024 * 1024  # de um pedido comum; as rotas que recebem arquivos têm o limite delas
# Caminhos chamados por clientes de outras origens (Claude, MCP Inspector...). O painel é só da mesma origem.
CORS_PREFIXES = ("/mcp", "/oauth/token", "/oauth/register", "/oauth/revoke", "/.well-known/")

SECURITY_HEADERS = {
    b"x-frame-options": b"DENY",
    b"x-content-type-options": b"nosniff",
    b"referrer-policy": b"same-origin",
    b"content-security-policy": b"default-src 'self'; img-src 'self' data: https:; style-src 'self' 'unsafe-inline'; "
                                b"script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; "
                                b"object-src 'none'",
}


class SecurityHeadersMiddleware:
    """Cabeçalhos de segurança em todas as respostas (ASGI puro, para não atrapalhar o streaming do MCP)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                message["headers"] = headers + [(k, v) for k, v in SECURITY_HEADERS.items() if k not in present]
            await send(message)

        await self.app(scope, receive, with_headers if scope["type"] == "http" else send)


class PathCORSMiddleware:
    """CORS só nos endereços de máquina (MCP, OAuth e metadados)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.cors = CORSMiddleware(
            app, allow_origins=["*"], allow_methods=["GET", "POST", "DELETE", "OPTIONS"], allow_headers=["*"],
            expose_headers=["Mcp-Session-Id", "Mcp-Protocol-Version", "WWW-Authenticate"], allow_credentials=False,
            max_age=600,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        machine = scope["type"] == "http" and scope.get("path", "").startswith(CORS_PREFIXES)
        await (self.cors if machine else self.app)(scope, receive, send)


def _prepare_storage(settings: Settings) -> None:
    settings.ensure_dirs()
    if settings.auto_migrate:
        upgrade_database(settings)
    init_engine(settings.effective_database_url)
    settings_store.clear_cache()
    with db_session() as session:
        if session.scalar(select(User.id).limit(1)) is None:
            log.warning("Nenhum usuário cadastrado. Crie o primeiro com: python -m app criar-superadmin")


def create_app(settings: Settings | None = None, *, news_transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    settings = settings or get_settings()
    setup_logging(settings)
    _prepare_storage(settings)

    services = Services(settings, news_transport=news_transport)
    set_services(services)
    _server, manager, endpoint = build_mcp()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with manager.run():
            if settings.start_background_tasks:
                await services.start()
            log.info("OBS Agente %s no ar em http://%s:%s", __version__, settings.host, settings.port)
            try:
                yield
            finally:
                await services.stop()

    app = FastAPI(
        title="OBS Agente", version=__version__, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan,
        max_body_size=MAX_BODY,
        # A telemetria do FastAPI não é usada, e o opentelemetry-api que o SDK do MCP traz é incompatível com ela.
        telemetry={"tracing": False, "metrics": False, "logs": False, "operation_spans": False},
    )

    # As telas do OBS ficam noutro endereço, sem o painel por trás. Vem primeiro: ali nada mais pode responder.
    app.router.routes.insert(0, Host(SCREENS_HOST, app=screens_server.build(services)))

    # Rota ASGI direta: o MCP não pode ser redirecionado por causa da barra no fim.
    for path in ("/mcp", "/mcp/"):
        app.router.routes.append(Route(path, endpoint=endpoint, methods=["GET", "POST", "DELETE"]))

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    for module in (auth, painel, controle, telas, gc, conteudo, artes, musica, automacao, admin, sistema):
        app.include_router(module.router)
    app.include_router(oauth_router)

    @app.get("/saude")
    async def health() -> JSONResponse:
        """Sem login, para o instalador e para monitoramento: por isso não traz endereços, pastas nem erros."""
        collected, backup = services.collector.status.last_success_at, services.backup.status()
        return JSONResponse({
            "status": "ok",
            "versao": __version__,
            "hora_local": now_local().isoformat(timespec="seconds"),
            "obs": {"conectado": services.obs.state.connected},
            "automacao": services.engine.display_state(),
            "noticias": {"ultima_coleta": collected.isoformat() if collected else None},
            "copia_seguranca": {key: backup[key] for key in ("situacao", "ultima")},
        }, headers={"Cache-Control": "no-store"})

    @app.get("/robots.txt")
    async def robots() -> PlainTextResponse:
        return PlainTextResponse("User-agent: *\nDisallow: /\n")

    @app.get("/favicon.ico")
    async def favicon() -> Response:
        return Response(status_code=204)

    @app.exception_handler(LoginRequired)
    async def _login_required(_request: Request, exc: LoginRequired) -> RedirectResponse:
        return RedirectResponse(login_url(exc.next_url), status_code=303)

    @app.exception_handler(Forbidden)
    async def _forbidden(request: Request, exc: Forbidden) -> Response:
        return render(request, "erro.html", status_code=403, titulo="Sem permissão",
                      mensagem=f"Seu usuário não tem a permissão necessária: {PERMISSIONS[exc.permission]}.")

    def _wants_page(request: Request) -> bool:
        return "text/html" in request.headers.get("accept", "") and not request.url.path.startswith(CORS_PREFIXES)

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException) -> Response:
        if not _wants_page(request):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        await load_principal(request)
        title, message = {
            404: ("Página não encontrada", "O endereço pedido não existe."),
            405: ("Página não encontrada", "Este endereço só funciona pelos botões do painel."),
        }.get(exc.status_code, ("Não deu certo", str(exc.detail)))
        return render(request, "erro.html", status_code=exc.status_code, titulo=title, mensagem=message)

    @app.exception_handler(RequestValidationError)
    async def _bad_address(request: Request, _exc: RequestValidationError) -> Response:
        """Letra no lugar do número, como /usuarios/abc: para quem digitou, a página não existe."""
        return await _http_error(request, HTTPException(404))

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, _exc: Exception) -> Response:
        """Defeito nosso. O servidor grava o detalhe no log depois desta resposta."""
        if not _wants_page(request):
            return JSONResponse({"detail": "Erro interno."}, status_code=500)
        return render(request, "erro.html", status_code=500, titulo="Algo deu errado", mensagem=(
            "O sistema encontrou um erro nesta página. A automação continua funcionando. Tente de novo; se acontecer outra "
            "vez, avise quem cuida do sistema: o detalhe está no log."))

    # O último adicionado é o mais externo.
    app.add_middleware(PathCORSMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    return app
