"""Acompanha as telas abertas no OBS.

Cada tela pergunta pelos dados a cada 2 s, e isso serve de sinal de vida. Se uma que está aparecendo se cala, a página
travou ou o OBS abriu antes do sistema e ela nem carregou: o sistema aperta o "Atualizar" dela.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.db.models import Screen
from app.obs.client import ObsError
from app.obs.service import ObsService
from app.screens import service

if TYPE_CHECKING:
    from app.services import Services

log = logging.getLogger(__name__)

EVERY_S = 5.0
SILENT_S = 15.0  # aparecendo e calada por este tempo: travou
HIDDEN_SILENT_S = 200.0  # escondida, o navegador deixa a página acordar só uma vez por minuto
REFRESH_AGAIN_S = 30.0
PAINT_S = 0.6  # da resposta da página até a imagem dela estar desenhada
MAX_PROBLEMS = 10


@dataclass
class Life:
    """O que se sabe da página de uma tela."""

    version: int = 0
    heard_at: float = float("-inf")
    visible: bool = False
    refreshed_at: float = float("-inf")
    problems: list[str] = field(default_factory=list)  # erros da versão `version`


async def refresh_page(obs: ObsService, source_uuid: str) -> None:
    await obs.call("PressInputPropertiesButton", inputUuid=source_uuid, propertyName="refreshnocache")


class Screens:
    def __init__(self, services: Services) -> None:
        self.services = services
        self.lives: dict[int, Life] = {}
        self.photo = asyncio.Lock()  # uma foto de cada vez: ela usa o preview

    @staticmethod
    def _clock() -> float:
        return asyncio.get_running_loop().time()

    def _life(self, screen: Screen, version: str) -> Life:
        life, number = self.lives.setdefault(screen.id, Life()), int(version) if version.isdecimal() else 0
        if life.version != number:
            life.version, life.problems = number, []
        return life

    def heard(self, screen: Screen, *, version: str, visible: bool) -> None:
        life = self._life(screen, version)
        life.heard_at, life.visible = self._clock(), visible

    def complained(self, screen: Screen, text: str, *, version: str) -> None:
        problems = self._life(screen, version).problems
        if text and text not in problems and len(problems) < MAX_PROBLEMS:
            problems.append(text)
            log.info("Tela '%s': %s", screen.name, text)

    def problems(self, screen: Screen) -> list[str]:
        """Erros que a página avisou, na versão que está valendo."""
        life = self.lives.get(screen.id)
        return list(life.problems) if life and life.version == screen.version else []

    async def painted(self, screens: Iterable[Screen], *, since: float, timeout_s: float = 6.0) -> bool:
        """Espera cada tela aparecer com a versão certa. False: alguma não respondeu."""
        waiting = [screen for screen in screens if screen.version]
        deadline = self._clock() + timeout_s
        while waiting := [s for s in waiting if not ((life := self.lives.get(s.id)) and life.visible
                                                     and life.version == s.version and life.heard_at >= since)]:
            if self._clock() > deadline:
                return False
            await asyncio.sleep(0.05)
        await asyncio.sleep(PAINT_S)
        return True

    # ------------------------------------------------------------------ ronda
    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.look()
                await self.services.overlay.clean_up()
            except ObsError as exc:
                log.info("Telas: %s", exc)
            except Exception:  # noqa: BLE001
                log.exception("Erro inesperado ao acompanhar as telas")
            try:
                await asyncio.wait_for(stop.wait(), EVERY_S)
            except TimeoutError:
                pass

    async def look(self) -> None:
        """Atualiza no OBS as páginas que pararam de responder."""
        obs, clock = self.services.obs, self._clock()
        if not obs.state.connected:
            for life in self.lives.values():
                life.heard_at = float("-inf")  # o OBS fechou, e as páginas com ele
            return
        for screen in service.list_screens():
            source = obs.state.source_by_uuid(screen.source_uuid)
            life = self.lives.setdefault(screen.id, Life(heard_at=clock))
            if source is None or not screen.version or clock - max(life.heard_at, life.refreshed_at) < SILENT_S:
                continue
            showing = (await obs.call("GetSourceActive", sourceUuid=source.uuid))["videoShowing"]
            if not showing and (screen.restart or clock - life.heard_at < HIDDEN_SILENT_S):
                continue
            if clock - life.refreshed_at >= REFRESH_AGAIN_S:
                life.refreshed_at = clock
                log.warning("A tela '%s' parou de responder: atualizando a página dela no OBS", screen.name)
                await refresh_page(obs, source.uuid)
