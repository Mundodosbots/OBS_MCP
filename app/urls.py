"""URL pública (túnel) e URLs derivadas para OAuth/MCP."""

from __future__ import annotations

from starlette.requests import Request

from app import settings_store
from app.config import get_settings


def configured_public_url() -> str:
    override = settings_store.system().public_url
    value = override or get_settings().public_url
    return value.strip().rstrip("/")


def request_base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def public_base(request: Request) -> str:
    """Base usada como issuer/recurso: a URL pública configurada; sem ela, a da própria requisição."""
    return configured_public_url() or request_base_url(request)


def mcp_resource(request: Request) -> str:
    return public_base(request) + "/mcp"


def mcp_resource_candidates(request: Request) -> set[str]:
    """Audiências aceitas para tokens OAuth no /mcp."""
    values = {mcp_resource(request), request_base_url(request) + "/mcp"}
    configured = configured_public_url()
    if configured:
        values.add(configured + "/mcp")
    return {v.rstrip("/") for v in values}


def protected_resource_metadata_url(request: Request) -> str:
    return public_base(request) + "/.well-known/oauth-protected-resource/mcp"
