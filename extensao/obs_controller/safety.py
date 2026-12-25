"""Travas da rádio: segredos mascarados e confirmação no que é de alto impacto."""

from __future__ import annotations

import inspect
import json
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

MASK = "***"
CONFIRM_TTL_S = 120
_SECRET_KEYS = {"key", "stream_key", "streamkey", "password", "passphrase", "bearer_token", "token", "secret"}
# Senha de câmera pode ter @ e até barra: com "usuario:" na frente, vale o último @ do endereço.
_URL_LOGIN = re.compile(r"(\w+://)(?:[^/\s@]*:\S*|[^/\s?#]+)@")
_URL_SECRET = re.compile(r"(?<![a-z])((?:key|token|pass|password|passphrase|pwd|secret|streamid)=)[^&\s]+", re.IGNORECASE)


def mask(value: Any) -> Any:
    """Troca por *** chaves, senhas e o que houver de senha dentro de endereços (câmera IP, SRT)."""
    if isinstance(value, dict):
        return {k: MASK if v and str(k).lower() in _SECRET_KEYS else mask(v) for k, v in value.items()}
    if isinstance(value, list):
        return [mask(v) for v in value]
    if isinstance(value, str):
        return _URL_SECRET.sub(rf"\1{MASK}", _URL_LOGIN.sub(rf"\1{MASK}@", value))
    return value


def has_mask(value: Any) -> bool:
    """Diz se o valor carrega um *** nosso: gravar isso de volta no OBS apagaria a senha de verdade."""
    if isinstance(value, dict):
        return any(has_mask(v) for v in value.values())
    if isinstance(value, list):
        return any(has_mask(v) for v in value)
    return isinstance(value, str) and (value == MASK or f"{MASK}@" in value or f"={MASK}" in value)


def require_confirmation(fn: Callable[..., Awaitable[Any]], question: str) -> Callable[..., Awaitable[Any]]:
    """Devolve a mesma função com `confirmado`: a 1ª chamada só pergunta; a 2ª, igual e em até 2 min, executa."""
    pending: dict[str, float] = {}

    async def guarded(confirmado: bool = False, **kwargs: Any) -> Any:
        key = json.dumps(kwargs, sort_keys=True, default=str)
        asked_at = pending.pop(key, None)
        if confirmado and asked_at is not None and time.monotonic() - asked_at <= CONFIRM_TTL_S:
            return await fn(**kwargs)
        pending[key] = time.monotonic()
        return {
            "precisa_confirmar": True,
            "pergunta": f"Confirma {question.format(**kwargs)}?",
            "como": "Nada foi feito. Pergunte ao usuário e espere a resposta. Só depois do SIM dele chame de novo, "
                    "com os mesmos dados e confirmado=true (vale por 2 minutos).",
        }

    sig = inspect.signature(fn)
    extra = inspect.Parameter("confirmado", inspect.Parameter.KEYWORD_ONLY, default=False, annotation=bool)
    guarded.__signature__ = sig.replace(parameters=[*sig.parameters.values(), extra])  # type: ignore[attr-defined]
    return guarded
