"""Execução das ações do painel: CSRF, auditoria e a mensagem que a pessoa vai ler."""

from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Request
from fastapi.responses import RedirectResponse
from starlette.datastructures import FormData

from app import ops
from app.audit import log as audit
from app.auth.permissions import Principal
from app.web.deps import EXPIRED, redirect, verify_csrf

log = logging.getLogger(__name__)

Work = Callable[[dict[str, str]], Awaitable[str] | str]


async def run_action(request: Request, principal: Principal, action: str, work: Work, *, back: str,
                     form: FormData | None = None, audit_args: dict[str, Any] | None = None) -> RedirectResponse:
    """`work` recebe os campos do formulário e devolve a frase de sucesso. `audit_args` troca o que vai para a auditoria
    (por padrão, os campos)."""
    if form is None:
        form = await request.form()
    if not verify_csrf(request, form):
        return redirect(back, erro=EXPIRED)
    data = {k: v for k, v in form.items() if k != "csrf" and isinstance(v, str)}
    started, message, error = time.monotonic(), "", ""
    try:
        result = work(data)
        message = (await result if inspect.isawaitable(result) else result) or "Feito."
    except ops.FRIENDLY_ERRORS as exc:
        error = str(exc)
    except Exception:  # noqa: BLE001
        log.exception("Erro inesperado na ação '%s' do painel", action)
        error = "Não deu certo por um erro interno. O motivo está no log do sistema."
    audit.record(source="painel", action=action, result="erro" if error else "ok", principal=principal,
                 args=data if audit_args is None else audit_args, detail=error or message[:500],
                 duration_ms=int((time.monotonic() - started) * 1000))
    return redirect(back, ok=message, erro=error)
