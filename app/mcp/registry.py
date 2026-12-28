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
    idempotent: bool = False

    def needs_confirmation(self, args: Any) -> bool:
        if self.high_impact:
            return True
        if self.is_high_impact is not None:
            return bool(self.is_high_impact(args))
        return False

    def input_schema(self) -> dict[str, Any]:
        schema = self.model.model_json_schema()
        schema.pop("title", None)
        return schema


TOOLS: dict[str, ToolDef] = {}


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
                idempotent=idempotent,
            )
        )
        return fn

    return decorator
