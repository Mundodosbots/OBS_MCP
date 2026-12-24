"""Auditoria: toda chamada MCP e toda ação do painel/automação que mexe no ar fica registrada."""

from __future__ import annotations

import logging
from typing import Any

from app.auth.permissions import Principal
from app.db.models import AuditLog
from app.db.session import db_session
from app.redact import mask_credentials, mask_data

log = logging.getLogger(__name__)

_SENSITIVE = ("senha", "password", "secret", "token", "chave")
_MAX_STR = 500


def _sanitize(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return "…"
    if isinstance(value, dict):
        clean = {}
        for k, v in list(value.items())[:50]:
            if any(s in str(k).lower() for s in _SENSITIVE):
                clean[k] = "***"
            else:
                clean[k] = _sanitize(v, depth + 1)
        return clean
    if isinstance(value, (list, tuple)):
        return [_sanitize(v, depth + 1) for v in list(value)[:50]]
    if isinstance(value, str):
        value = mask_credentials(value)
        return value[:_MAX_STR] + "…" if len(value) > _MAX_STR else value
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return mask_credentials(str(value))[:_MAX_STR]


def record(
    *,
    source: str,
    action: str,
    result: str,
    principal: Principal | None = None,
    args: dict[str, Any] | None = None,
    detail: str = "",
    duration_ms: int | None = None,
    ip: str = "",
) -> None:
    try:
        with db_session() as session:
            session.add(
                AuditLog(
                    source=source,
                    action=action[:100],
                    result=result[:20],
                    user_id=principal.user_id if principal and principal.user_id else None,
                    username=principal.username if principal else "",
                    credential=(principal.credential_text if principal else "")[:200],
                    args=_sanitize(mask_data(args)) if args else None,
                    detail=mask_credentials(detail or "")[:4000],
                    duration_ms=duration_ms,
                    ip=(ip or (principal.ip if principal else ""))[:64],
                )
            )
    except Exception:  # noqa: BLE001 - auditoria nunca derruba a operação
        log.exception("Falha ao gravar auditoria (%s %s)", source, action)
