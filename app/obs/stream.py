"""Acompanha a transmissão: anota quando começa, cai, volta e para, e resume a saúde dela.

Quem transmite é o próprio OBS, e ele reconecta sozinho quando a internet cai. Aqui só se observa.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass

from app.audit import log as audit
from app.auth.permissions import SYSTEM_PRINCIPAL
from app.obs.service import ObsService
from app.obs.state import ObsState

log = logging.getLogger(__name__)

WINDOW_S = 60.0
WARN_PERCENT, BAD_PERCENT = 1.0, 5.0


@dataclass(frozen=True)
class StreamHealth:
    level: str  # sem_noticia | fora | ok | atencao | problema
    text: str
    lost_percent: float = 0.0  # quadros perdidos no último minuto


class StreamMonitor:
    def __init__(self, obs: ObsService) -> None:
        self.obs = obs
        self._samples: deque[tuple[float, int, int]] = deque()  # hora, quadros perdidos, total de quadros
        self._down_since: float | None = None
        self._was_live = False  # estava no ar na última vez que o OBS respondeu
        obs.add_state_listener(self._on_state)

    def _on_state(self, _previous: ObsState, state: ObsState) -> None:
        now, stream = time.monotonic(), state.stream
        if not state.connected:
            if self._was_live and self._down_since is None:
                self._down_since = now
                self._record("transmissao_sem_noticia", "erro", "o OBS fechou, ou a conexão com ele caiu, com a "
                                                                "transmissão no ar")
            return
        if stream.active and stream.reconnecting:
            if self._down_since is None:
                self._down_since = now
                self._record("transmissao_caiu", "erro", "a transmissão caiu; o OBS está tentando reconectar")
        elif stream.active:
            if self._down_since is not None:
                self._record("transmissao_voltou", "ok", f"a transmissão voltou depois de {now - self._down_since:.0f} s")
            elif not self._was_live:
                self._record("transmissao_no_ar", "ok", "a transmissão está no ar")
            self._down_since = None
        elif self._was_live:
            dropped = self._down_since is not None
            self._record("transmissao_parou", "erro" if dropped else "ok",
                         "a transmissão caiu e não voltou" if dropped else "a transmissão parou")
            self._down_since = None
        self._was_live = stream.active
        self._sample(now, stream.skipped_frames, stream.total_frames, stream.active)

    def _sample(self, now: float, skipped: int, total: int, active: bool) -> None:
        if not active or (self._samples and total < self._samples[-1][2]):  # parou, ou começou outra do zero
            self._samples.clear()
        if active:
            self._samples.append((now, skipped, total))
        while self._samples and now - self._samples[0][0] > WINDOW_S:
            self._samples.popleft()

    @staticmethod
    def _record(action: str, result: str, detail: str) -> None:
        log.log(logging.INFO if result == "ok" else logging.WARNING, "OBS: %s", detail)
        audit.record(source="obs", action=action, result=result, principal=SYSTEM_PRINCIPAL, detail=detail)

    def health(self) -> StreamHealth:
        stream = self.obs.state.stream
        if not self.obs.state.connected:
            return StreamHealth("sem_noticia", "Sem notícia: o OBS não está respondendo")
        if not stream.active:
            return StreamHealth("fora", "Fora do ar")
        if stream.reconnecting:
            return StreamHealth("problema", "Caiu: o OBS está tentando reconectar")
        lost = 0.0
        if len(self._samples) > 1:
            (_, skipped0, total0), (_, skipped, total) = self._samples[0], self._samples[-1]
            lost = 100 * (skipped - skipped0) / max(total - total0, 1)
        text = f"No ar, {lost:.1f}% de quadros perdidos no último minuto".replace(".", ",")
        if lost >= BAD_PERCENT:
            return StreamHealth("problema", f"{text}: a internet não está dando conta", lost)
        if lost >= WARN_PERCENT:
            return StreamHealth("atencao", f"{text}: a internet está oscilando", lost)
        return StreamHealth("ok", text, lost)
