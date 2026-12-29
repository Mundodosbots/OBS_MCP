"""Confirmação simples de ações de alto impacto.

Chamada com `confirmado=false` registra uma ação pendente (credencial + tool + argumentos + o que foi
perguntado, 120 s) e devolve um resumo para o agente perguntar ao usuário. Chamada com `confirmado=true`
só executa se existir a mesma ação pendente, da mesma credencial, dentro da validade, e se a pergunta
continuar a mesma: "a cena banner" pode ser outra se o OBS mudou nesse meio tempo. Credencial é a conexão
do usuário (sessão, token pessoal ou conexão OAuth), que não muda quando o token de acesso é renovado.

O que é grande, como o HTML de uma tela, não precisa vir de novo com o "sim": vale o que veio com a pergunta. Um agente
que reescrevesse milhares de letras trocaria alguma, e a pergunta nunca seria a mesma.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from app.auth.permissions import Principal

TTL_SECONDS = 120


def credential_key(principal: Principal) -> str:
    return f"{principal.credential_kind}:{principal.credential_id}:{principal.user_id}"


def canonical_args(args: dict[str, Any], without: Collection[str] = ()) -> str:
    cleaned = {k: v for k, v in args.items() if k != "confirmado" and k not in without}
    return json.dumps(cleaned, sort_keys=True, ensure_ascii=False, default=str)


@dataclass(frozen=True)
class Pending:
    who: str
    tool: str
    args: dict[str, Any]
    question: str
    expires: float


class ConfirmationStore:
    def __init__(self, ttl_s: float = TTL_SECONDS) -> None:
        self.ttl_s = ttl_s
        self._pending: dict[str, Pending] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(principal: Principal, tool: str, args: dict[str, Any], question: str) -> str:
        return f"{credential_key(principal)}|{tool}|{canonical_args(args)}|{question}"

    def _purge(self, now: float) -> None:
        for key in [k for k, pending in self._pending.items() if pending.expires <= now]:
            self._pending.pop(key, None)

    def request(self, principal: Principal, tool: str, args: dict[str, Any], question: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._purge(now)
            self._pending[self._key(principal, tool, args, question)] = Pending(
                credential_key(principal), tool, args, question, now + self.ttl_s)

    def consume(self, principal: Principal, tool: str, args: dict[str, Any], question: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._purge(now)
            return self._pending.pop(self._key(principal, tool, args, question), None) is not None

    def complete(self, principal: Principal, tool: str, args: dict[str, Any], kept: Collection[str]) -> dict[str, Any]:
        """Os argumentos do "sim" com os campos grandes da pergunta, se eles não vieram de novo."""
        who, small = credential_key(principal), canonical_args(args, kept)
        with self._lock:
            self._purge(time.monotonic())
            same = [p for p in self._pending.values()
                    if p.who == who and p.tool == tool and canonical_args(p.args, kept) == small]
        if not same:
            return args
        asked = max(same, key=lambda p: p.expires).args
        return args | {name: asked[name] for name in kept if not args.get(name)}
