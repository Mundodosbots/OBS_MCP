"""Servidor MCP (Streamable HTTP, stateless) montado em /mcp com autenticação Bearer própria."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import time
from typing import Any

import mcp_types as types
from mcp.server.lowlevel.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from app import __version__
from app.audit import log as audit
from app.auth.permissions import PERMISSIONS, Principal
from app.auth.tokens import principal_from_bearer
from app.config import get_settings
from app.db.session import db_session
from app.mcp import tools as _tools  # noqa: F401  (registra as tools)
from app.mcp.registry import TOOLS, ToolCtx, ToolDef, ToolReply
from app.ops import FRIENDLY_ERRORS
from app.ratelimit import RateLimiter
from app.redact import mask_credentials, mask_data
from app.services import get_services
from app.urls import mcp_resource_candidates, protected_resource_metadata_url
from app.validation import explain

log = logging.getLogger(__name__)

current_principal: contextvars.ContextVar[Principal | None] = contextvars.ContextVar("obs_principal", default=None)

TOOL_TIMEOUT_S = 60

INSTRUCTIONS = (
    "Servidor de controle do OBS Studio da Rádio 93 FM (Sinop-MT, fuso America/Cuiaba). Responda em português. "
    "Use estado_geral para ver o que está no ar, e listar_cenas e listar_fontes para saber os nomes. Com a transmissão "
    "no ar, não faça testes nem mude nada que o usuário não tenha pedido. Ferramentas marcadas como ALTO IMPACTO "
    "exigem que você pergunte ao usuário e espere um SIM explícito: chame primeiro com confirmado=false, faça "
    "exatamente a pergunta devolvida e só então chame de novo com confirmado=true. Em emergência no ar use "
    "botao_panico (não para a transmissão). O modo automático roda sozinho no servidor: você só liga, desliga, "
    "consulta e configura. "
    "ARTES DE PATROCINADOR: você cria e ajusta as artes por aqui. Os anexos da conversa não chegam a este servidor: "
    "para receber foto ou logo do usuário, use pedir_imagem e passe o link. Depois use ver_arte para olhar, "
    "criar_arte (SVG) ou ajustar_imagem para montar, mostre o resultado e o link, e só com a aprovação do usuário "
    "chame usar_arte_no_patrocinador."
)


def _principal(ctx: Any) -> Principal:
    request = getattr(ctx, "request", None)
    if request is not None:
        state = request.scope.get("state") or {}
        principal = state.get("obs_principal") if isinstance(state, dict) else None
        if principal is not None:
            return principal
    principal = current_principal.get()
    if principal is None:
        raise PermissionError("Requisição sem credencial válida.")
    return principal


def _tool_annotations(tool: ToolDef) -> types.ToolAnnotations:
    return types.ToolAnnotations(
        title=tool.title,
        read_only_hint=tool.read_only,
        destructive_hint=(tool.high_impact or tool.is_high_impact is not None) if not tool.read_only else None,
        idempotent_hint=tool.idempotent if not tool.read_only else None,
        open_world_hint=False,
    )


async def handle_list_tools(ctx: Any, _params: Any) -> types.ListToolsResult:
    principal = _principal(ctx)
    tools = [
        types.Tool(
            name=t.name,
            title=t.title,
            description=t.description,
            input_schema=t.input_schema(),
            annotations=_tool_annotations(t),
        )
        for t in TOOLS.values()
        if principal.has(t.permission)
    ]
    return types.ListToolsResult(tools=tools)


def _text(text: str, *, is_error: bool = False, data: dict | None = None,
          images: list[tuple[str, str]] | None = None) -> types.CallToolResult:
    """Toda resposta sai por aqui, sem as senhas que possam estar em nomes, endereços e configurações do OBS."""
    content: list[Any] = [types.TextContent(text=mask_credentials(text, own_links=False))]
    content.extend(types.ImageContent(data=b64, mime_type=mime) for b64, mime in images or [])
    return types.CallToolResult(content=content, is_error=is_error,
                                structured_content=mask_data(data, own_links=False))


def _render(output: Any) -> types.CallToolResult:
    if isinstance(output, ToolReply):
        return _text(output.text, data=output.data, images=output.images)
    if isinstance(output, dict):
        output = mask_data(output, own_links=False)  # antes de virar texto: depois, a máscara estragaria o JSON
        return _text(json.dumps(output, ensure_ascii=False, indent=2, default=str), data=output)
    return _text(output)


async def handle_call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
    started = time.monotonic()
    principal = _principal(ctx)
    name = params.name
    raw_args = dict(params.arguments or {})
    tool = TOOLS.get(name)

    def _audit(result: str, detail: str = "") -> None:
        audit.record(source="mcp", action=name, result=result, principal=principal, args=raw_args, detail=detail,
                     duration_ms=int((time.monotonic() - started) * 1000))

    if tool is None:
        _audit("erro", "ferramenta desconhecida")
        return _text(f"Ferramenta desconhecida: {name}", is_error=True)
    if not principal.has(tool.permission):
        _audit("negado", f"sem permissão '{tool.permission}'")
        return _text(f"Sem permissão: '{name}' exige a permissão '{tool.permission}' "
                     f"({PERMISSIONS.get(tool.permission, '')}).", is_error=True)
    try:
        args = tool.model.model_validate(raw_args)
    except ValidationError as exc:
        _audit("erro", "argumentos inválidos")
        return _text(f"Argumentos inválidos. {explain(exc)}.", is_error=True)

    services = get_services()
    tctx = ToolCtx(services=services, principal=principal)
    try:
        if tool.needs_confirmation(args):
            store = services.confirmations
            validated = args.model_dump(mode="json")
            detail, question = await tool.confirm(tctx, args) if tool.confirm else (name, f"Vou executar {name}. Posso?")
            if not (getattr(args, "confirmado", False) and store.consume(principal, name, validated, question)):
                store.request(principal, name, validated, question)
                _audit("pendente", detail)
                return _text(
                    f"AÇÃO PENDENTE (ainda NÃO executada): {detail}.\n"
                    f"Pergunte ao usuário exatamente: \"{question}\"\n"
                    "Só chame esta ferramenta de novo, com os mesmos argumentos e confirmado=true, depois de um "
                    "SIM explícito do usuário. A confirmação vale por 120 segundos.",
                    data={"status": "pendente", "acao": detail, "pergunta": question, "validade_s": 120},
                )
        output = await asyncio.wait_for(tool.handler(tctx, args), timeout=TOOL_TIMEOUT_S)
    except FRIENDLY_ERRORS as exc:
        _audit("erro", str(exc))
        return _text(str(exc), is_error=True)
    except TimeoutError:
        _audit("erro", "tempo limite")
        return _text(f"A operação passou de {TOOL_TIMEOUT_S} s e foi interrompida.", is_error=True)
    except Exception as exc:  # noqa: BLE001
        log.exception("Erro na tool %s", name)
        _audit("erro", f"{exc.__class__.__name__}: {exc}")
        return _text(f"Erro inesperado: {exc}", is_error=True)
    result = _render(output)
    summary = result.content[0].text if result.content and hasattr(result.content[0], "text") else ""
    _audit("ok", summary[:500])
    return result


def build_server() -> Server:
    return Server(
        "obs-agente",
        version=__version__,
        title="OBS — Rádio 93 FM",
        instructions=INSTRUCTIONS,
        on_list_tools=handle_list_tools,
        on_call_tool=handle_call_tool,
    )


class MCPEndpoint:
    """ASGI: valida o Bearer (token pessoal ou OAuth) e repassa ao gerenciador do MCP."""

    def __init__(self, manager: StreamableHTTPSessionManager) -> None:
        self.manager = manager
        self.limiter = RateLimiter(get_settings().mcp_rate_per_minute, 60)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope)
        ip = request.client.host if request.client else ""
        header = request.headers.get("authorization", "")
        principal: Principal | None = None
        provided = header[:7].lower() == "bearer " and len(header) > 7
        if provided:
            token = header[7:].strip()
            allowed = mcp_resource_candidates(request)

            def _check() -> Principal | None:
                with db_session() as session:
                    return principal_from_bearer(
                        session, token, ip=ip, resource_ok=lambda res: _norm(res) in allowed
                    )

            principal = await run_in_threadpool(_check)
        if principal is None:
            metadata_url = protected_resource_metadata_url(request)
            challenge = f'Bearer resource_metadata="{metadata_url}"'
            if provided:
                challenge += ', error="invalid_token", error_description="token invalido, expirado ou revogado"'
            response = JSONResponse(
                {"error": "invalid_token" if provided else "unauthorized",
                 "error_description": "Autenticação necessária (Bearer)."},
                status_code=401,
                headers={"WWW-Authenticate": challenge},
            )
            await response(scope, receive, send)
            return
        key = f"{principal.credential_kind}:{principal.credential_id}"
        if not self.limiter.allow(key):
            response = JSONResponse({"error": "rate_limited", "error_description": "Muitas requisições."},
                                    status_code=429, headers={"Retry-After": "10"})
            await response(scope, receive, send)
            return
        scope.setdefault("state", {})["obs_principal"] = principal
        reset = current_principal.set(principal)
        try:
            await self.manager.handle_request(scope, receive, send)
        finally:
            current_principal.reset(reset)


def _norm(url: str) -> str:
    return (url or "").rstrip("/")


def build_mcp() -> tuple[Server, StreamableHTTPSessionManager, MCPEndpoint]:
    server = build_server()
    manager = StreamableHTTPSessionManager(
        app=server,
        json_response=get_settings().mcp_json_response,
        stateless=True,
        security_settings=None,
    )
    return server, manager, MCPEndpoint(manager)
