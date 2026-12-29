"""Registro das tools MCP: modelo de entrada, permissão, anotações e confirmação."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from app.auth.permissions import Principal
from app.services import Services


@dataclass
class ToolCtx:
    services: Services
    principal: Principal
    source: str = "mcp"
    target: str = ""  # uuid do que a pergunta citou: a ação mexe nele, mesmo que o nome já seja de outra coisa


@dataclass
class ToolReply:
    text: str
    data: dict[str, Any] | None = None
    images: list[tuple[str, str]] = field(default_factory=list)  # (base64, mime)


Handler = Callable[[ToolCtx, Any], Awaitable[str | dict | ToolReply]]
ConfirmFn = Callable[[ToolCtx, Any], Awaitable[tuple[str, str]]]
AskFn = Callable[[ToolCtx, Any], Awaitable[tuple[str, str] | None]]


@dataclass
class ToolDef:
    name: str
    title: str
    description: str
    permission: str
    model: type[BaseModel]
    handler: Handler
    read_only: bool = False
    high_impact: bool = False
    is_high_impact: Callable[[Any], bool] | None = None
    confirm: ConfirmFn | None = None
    ask_when: AskFn | None = None  # depende da situação: devolve a pergunta, ou None para fazer direto
    kept: tuple[str, ...] = ()  # campos grandes: depois da pergunta, não precisam vir de novo
    file_params: tuple[str, ...] = ()  # campos em que o ChatGPT pode mandar anexos da conversa
    idempotent: bool = False

    @property
    def may_ask(self) -> bool:
        return self.high_impact or self.is_high_impact is not None or self.ask_when is not None

    async def question(self, ctx: ToolCtx, args: Any) -> tuple[str, str] | None:
        """O que vai ser feito e a pergunta para o usuário. None: pode fazer sem perguntar."""
        if self.ask_when is not None:
            return await self.ask_when(ctx, args)
        if self.high_impact or (self.is_high_impact is not None and self.is_high_impact(args)):
            return await self.confirm(ctx, args) if self.confirm else (self.name, f"Vou executar {self.name}. Posso?")
        return None

    def input_schema(self) -> dict[str, Any]:
        schema = self.model.model_json_schema()
        return _inline(schema, schema.pop("$defs", {}))


def _inline(part: Any, shared: dict[str, Any]) -> Any:
    """O esquema sem `$ref`, que nem todo aplicativo entende, e sem os títulos que o pydantic inventa, que só ocupam espaço."""
    if isinstance(part, list):
        return [_inline(value, shared) for value in part]
    if not isinstance(part, dict):
        return part
    if "$ref" in part:
        own = {key: value for key, value in part.items() if key != "$ref"}
        return _inline(shared[part["$ref"].rpartition("/")[2]], shared) | own
    return {key: {name: _inline(value, shared) for name, value in inside.items()} if key == "properties" else
            _inline(inside, shared) for key, inside in part.items() if key != "title" or not isinstance(inside, str)}


TOOLS: dict[str, ToolDef] = {}


def only_look() -> list[str]:
    """As ferramentas que só consultam: num dia de trabalho, elas são a maior parte da auditoria."""
    return [found.name for found in TOOLS.values() if found.read_only]


def register(tool: ToolDef) -> ToolDef:
    if tool.name in TOOLS:
        raise ValueError(f"tool duplicada: {tool.name}")
    TOOLS[tool.name] = tool
    return tool


def tool(
    name: str,
    *,
    title: str,
    description: str,
    permission: str,
    model: type[BaseModel],
    read_only: bool = False,
    high_impact: bool = False,
    is_high_impact: Callable[[Any], bool] | None = None,
    confirm: ConfirmFn | None = None,
    ask_when: AskFn | None = None,
    kept: tuple[str, ...] = (),
    file_params: tuple[str, ...] = (),
    idempotent: bool = False,
) -> Callable[[Handler], Handler]:
    def decorator(fn: Handler) -> Handler:
        register(
            ToolDef(
                name=name,
                title=title,
                description=description,
                permission=permission,
                model=model,
                handler=fn,
                read_only=read_only,
                high_impact=high_impact,
                is_high_impact=is_high_impact,
                confirm=confirm,
                ask_when=ask_when,
                kept=kept,
                file_params=file_params,
                idempotent=idempotent,
            )
        )
        return fn

    return decorator
