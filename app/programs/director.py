"""Troca de programa: percebe quando um começa e põe a tela dele no ar, se a rádio quiser que isso seja automático.

A troca sozinha só acontece no começo de um programa e com o modo automático ligado. Nunca por cima de uma notícia, de um
patrocinador ou de uma cena que alguém escolheu: espera a live voltar para uma câmera ou para a tela de um programa.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, TypeVar

from app import settings_store
from app.audit import log as audit
from app.auth.permissions import SYSTEM_PRINCIPAL
from app.automation.engine import Mode
from app.db.models import Program
from app.obs import resolver, sound
from app.obs.client import ObsError
from app.obs.state import ObsState, Scene
from app.obs.switcher import OperatorTookOver
from app.programs import service as programs

if TYPE_CHECKING:
    from app.services import Services

log = logging.getLogger(__name__)
T = TypeVar("T")

EVERY_S = 1.0


class Director:
    def __init__(self, services: Services) -> None:
        self.services = services
        self.waiting = ""  # por que a tela do programa ainda não entrou
        self._looking = asyncio.Lock()

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.look()
            except ObsError as exc:
                self._wait(str(exc))
            except Exception:  # noqa: BLE001
                log.exception("Erro inesperado ao acompanhar os programas")
            try:
                await asyncio.wait_for(stop.wait(), EVERY_S)
            except TimeoutError:
                pass

    async def look(self) -> None:
        """Uma volta: vê que programa é agora e faz a troca que faltar."""
        async with self._looking:
            showing = programs.current()
            if (showing.program.id if showing.program else None) != programs.applied():
                automatic = settings_store.programs().troca_automatica and showing.origin != "manual"
                await self._began(showing.program, switch="auto" if automatic else "")
            programs.count_edition(showing)
            if programs.pending():
                await self._switch(showing.program)

    async def _began(self, program: Program | None, *, switch: str) -> None:
        programs.mark_started(program, switch=switch)
        self.waiting = ""
        self.services.engine.note(f"Começou o programa '{program.name}'" if program else "Nenhum programa neste horário")
        await self.services.gc.publish()

    async def start(self, program: Program | None, *, switch: bool) -> str:
        """Alguém começou ou encerrou um programa. Devolve o que aconteceu com a cena ('' = nada a trocar)."""
        async with self._looking:
            await self._began(program, switch="pedido" if switch else "")
            programs.count_edition(programs.current())
            if not switch:
                return ""
            before = self.services.obs.state.program
            try:
                await self._switch(program)
            except ObsError as exc:  # o pedido continua de pé: a próxima volta tenta de novo
                self._wait(str(exc))
        if programs.pending():
            return f"A tela dele entra assim que der: {self.waiting}."
        now = self.services.obs.state.program
        return f"No ar: {now.name}." if now and now != before else ""

    async def edit(self, change: Callable[[], T]) -> tuple[T, bool]:
        """Faz uma mudança no cadastro. Se por ela o programa de agora passa a ser outro, ele vale, mas a cena do ar fica: a
        volta do vigia espera a mudança terminar. Devolve o resultado dela e se o programa de agora mudou."""
        async with self._looking:
            result, program = change(), programs.current().program
            if (program.id if program else None) == programs.applied():
                return result, False
            await self._began(program, switch="")
            return result, True

    # ----------------------------------------------------------------- a troca
    def target(self, state: ObsState, program: Program | None) -> Scene | None:
        """A cena que deve estar no ar. Um programa sem cena não muda nada, a não ser tirar do ar a tela de outro programa."""
        if own := programs.scene_of(state, program):
            return own
        others = {scene for p in programs.active_programs() if (scene := programs.scene_of(state, p))}
        if state.program not in others:
            return None
        default = next((p for p in programs.active_programs() if p.is_default), None)
        return programs.scene_of(state, default) or resolver.default_camera(state, settings_store.roles())

    def _wait(self, reason: str) -> None:
        reason = reason.rstrip(".")  # vai no meio de uma frase
        if reason != self.waiting:
            log.info("A tela do programa espera: %s", reason)
        self.waiting = reason

    async def _switch(self, program: Program | None) -> None:
        services, asked = self.services, programs.pending() == "pedido"
        engine, state = services.engine, services.obs.state
        if not asked and not settings_store.programs().troca_automatica:
            return self._settled(program)
        if not state.connected:
            return self._wait("o OBS está desconectado")
        if program and program.scene_name and programs.scene_of(state, program) is None:
            return self._wait(f"a cena '{program.scene_name}' não está no OBS")
        scene = self.target(state, program)
        if scene is None or scene == state.program:
            return self._settled(program)
        if engine.busy or engine.airing.mark:
            return self._wait("há uma notícia ou um patrocinador no ar")
        if not asked and engine.mode != Mode.LIGADO:
            return self._wait("o modo automático está pausado" if engine.mode == Mode.PAUSADO_MANUAL else
                              "o modo automático está desligado")
        if not asked and state.program not in programs.base_scenes(state):
            return self._wait(f"está no ar '{state.program.name if state.program else '—'}', que não é câmera nem tela de "
                              "programa")
        if state.program:  # nada do que está tocando pode parar
            await sound.place(services.obs, scene.uuid, await sound.missing(services.obs, state.program.uuid, scene.uuid))
        try:
            await services.switcher.cut(scene, settings_store.programs().transicao, only_from=state.program,
                                        give_back_preview=True)
        except OperatorTookOver as exc:
            return self._wait(f"alguém trocou a cena agora mesmo ({exc})")
        self._settled(program)
        text = f"Entrou a cena '{scene.name}'" + (f", do programa '{program.name}'" if program else "")
        engine.note(text)
        audit.record(source="automacao", action="troca_de_programa", result="ok", principal=SYSTEM_PRINCIPAL, detail=text)

    def _settled(self, program: Program | None) -> None:
        programs.mark_started(program)
        self.waiting = ""
