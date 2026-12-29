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
from pydantic import BaseModel, ValidationError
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

# O ChatGPT pode ler só as primeiras 512 letras: o que não pode faltar vem antes.
INSTRUCTIONS = (
    "Controle do OBS Studio da Rádio 93 FM (Sinop-MT, fuso America/Cuiaba). Responda em português. Você é o operador e o "
    "designer: monta telas, programas, patrocinadores e artes, sem ninguém abrir o OBS. ALTO IMPACTO, ou mexer no que está "
    "no ar: a ferramenta devolve uma pergunta; faça-a ao usuário e só com o SIM chame de novo com confirmado=true. Com a "
    "transmissão no ar, não faça testes nem mude o que não foi pedido. Emergência: botao_panico (não para a transmissão). "
    "\n\nVER: estado_geral diz o que está no ar; listar_cenas, listar_fontes, listar_telas, listar_programas, "
    "listar_patrocinadores e listar_itens dizem os nomes; capturar_imagem mostra. "
    "\n\nTELAS: leia guia_das_telas antes de criar ou mudar uma tela em HTML. O caminho mais curto é criar_tela_do_modelo e "
    "depois editar_tela. Olhe sempre a foto que volta, conserte o que estiver torto e só então mostre ao usuário. Relógio, "
    "letreiro, programação, patrocinadores, produtos, música e tempo se atualizam sozinhos: para mudá-los, mude o dado "
    "(salvar_programa, editar_patrocinador, salvar_itens, configurar_radio, informar_musica), e não o HTML. "
    "\n\nCÂMERAS E SONS: listar_aparelhos mostra o que o PC do OBS enxerga, e por_aparelho_na_cena põe numa cena uma webcam, um "
    "NDI, uma câmera IP, um microfone, o som do PC ou uma janela. escolher_cameras diz quais cenas são as câmeras da rádio. "
    "\n\nPROGRAMAS: cada programa tem horário, cena própria e os patrocinadores dele. iniciar_programa e encerrar_programa "
    "trocam agora; a troca sozinha no horário se liga em configurar_programas. Programa ou quadro novo se faz inteiro por aqui, "
    "sem mudar o sistema: guia_das_telas tem o passo a passo. "
    "\n\nMODO AUTOMÁTICO: roda sozinho no servidor, pondo notícias e patrocinadores no ar; você só liga, desliga, consulta e "
    "configura. "
    "\n\nARTES: no ChatGPT, mande para a biblioteca, com receber_arquivos, o que o usuário anexou e as imagens que você gerou. "
    "Se não der, ou em outro aplicativo, use pedir_imagem e passe o link. Use ver_arte para olhar, criar_arte (SVG) ou "
    "ajustar_imagem para montar, mostre o "
    "resultado e só com a aprovação do usuário chame usar_arte_no_patrocinador. "
    "\n\nNunca invente preço, telefone, patrocinador, horário ou notícia: use só o que o usuário informou ou o que já está "
    "cadastrado."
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
        destructive_hint=tool.may_ask if not tool.read_only else None,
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
            _meta={"openai/fileParams": list(t.file_params)} if t.file_params else None,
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


def _summary(output: Any, result: types.CallToolResult) -> str:
    """O que vai para a auditoria: a frase do que foi feito ou, numa consulta, o começo do que ela mostrou."""
    if isinstance(output, dict) and output.get("mensagem"):
        return " ".join([output["mensagem"], *(output.get("avisos") or [])])
    text = result.content[0].text if result.content and hasattr(result.content[0], "text") else ""
    return " ".join(text.split())


def _ignored(args: BaseModel, raw: Any, where: str = "") -> list[str]:
    """Campos que vieram e a ferramenta não tem. O pydantic os joga fora calado, e o agente acharia que valeram."""
    found = []
    for name, value in raw.items() if isinstance(raw, dict) else ():
        if name not in type(args).model_fields:
            found += [] if name in (args.model_extra or {}) else [where + name]
            continue
        inside, given = getattr(args, name), value if isinstance(value, list) else [value]
        for one, part in zip(inside if isinstance(inside, list) else [inside], given, strict=False):
            if isinstance(one, BaseModel):
                found += _ignored(one, part, f"{where}{name}.")
    return list(dict.fromkeys(found))


def _noted(result: types.CallToolResult, ignored: list[str]) -> types.CallToolResult:
    if ignored:
        result.content.append(types.TextContent(text=f"ATENÇÃO: esta ferramenta não tem estes campos, e eles não valeram: "
                                                     f"{', '.join(ignored)}."))
    return result


def _without(big: list[str]) -> str:
    return f", mas sem {' nem '.join(big)} (já está guardado aqui)" if big else ""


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

    ignored, services = _ignored(args, raw_args), get_services()
    tctx, store = ToolCtx(services=services, principal=principal), services.confirmations
    try:
        confirmed = getattr(args, "confirmado", False)
        if confirmed and tool.kept:
            args = tool.model.model_validate(store.complete(principal, name, args.model_dump(mode="json"), tool.kept))
        if asked := await tool.question(tctx, args):
            (detail, question), validated = asked, args.model_dump(mode="json")
            if not (confirmed and store.consume(principal, name, validated, question)):
                store.request(principal, name, validated, question)
                _audit("pendente", detail)
                big = [field for field in tool.kept if validated.get(field)]
                again = f"com os mesmos argumentos e confirmado=true{_without(big)}"
                return _noted(_text(
                    f"AÇÃO PENDENTE (ainda NÃO executada): {detail}.\n"
                    f"Pergunte ao usuário exatamente: \"{question}\"\n"
                    f"Só chame esta ferramenta de novo, {again}, depois de um "
                    "SIM explícito do usuário. A confirmação vale por 120 segundos.",
                    data={"status": "pendente", "acao": detail, "pergunta": question, "validade_s": 120},
                ), ignored)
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
    _audit("ok", _summary(output, result)[:500])
    return _noted(result, ignored)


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
