"""Confirmação simples de ações de alto impacto.

Chamada com `confirmado=false` registra uma ação pendente (credencial + tool + argumentos + o que foi
perguntado, 120 s) e devolve um resumo para o agente perguntar ao usuário. Chamada com `confirmado=true`
só executa se existir a mesma ação pendente, da mesma credencial, dentro da validade, e se a pergunta
continuar a mesma: "a cena banner" pode ser outra se o OBS mudou nesse meio tempo. Credencial é a conexão
do usuário (sessão, token pessoal ou conexão OAuth), que não muda quando o token de acesso é renovado.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any

from app.auth.permissions import Principal

TTL_SECONDS = 120


def credential_key(principal: Principal) -> str:
    return f"{principal.credential_kind}:{principal.credential_id}:{principal.user_id}"


def canonical_args(args: dict[str, Any]) -> str:
    cleaned = {k: v for k, v in args.items() if k != "confirmado"}
    return json.dumps(cleaned, sort_keys=True, ensure_ascii=False, default=str)


class ConfirmationStore:
    def __init__(self, ttl_s: float = TTL_SECONDS) -> None:
        self.ttl_s = ttl_s
        self._pending: dict[str, float] = {}
        self._lock = threading.Lock()

    def _key(self, principal: Principal, tool: str, args: dict[str, Any], question: str) -> str:
        return f"{credential_key(principal)}|{tool}|{canonical_args(args)}|{question}"

    def _purge(self, now: float) -> None:
        for key in [k for k, exp in self._pending.items() if exp <= now]:
            self._pending.pop(key, None)

    def request(self, principal: Principal, tool: str, args: dict[str, Any], question: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._purge(now)
            self._pending[self._key(principal, tool, args, question)] = now + self.ttl_s

    def consume(self, principal: Principal, tool: str, args: dict[str, Any], question: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._purge(now)
            return self._pending.pop(self._key(principal, tool, args, question), None) is not None
