"""Zelador: deixa o OBS montado sem ninguém clicar em nada.

Cria e conserta as cenas do sistema, põe o GC por cima das câmeras, relê a senha do OBS quando ela muda e mede o som da
rádio até ele aparecer. Do que é do operador, só faz duas coisas: numa instalação nova, em que o OBS tem uma
cena só, ela vira a câmera; e cada câmera escolhida ganha o GC, por cima da imagem. Se alguém tirar o GC dela, fica sem.

Com a transmissão ou a gravação no ar, ou com uma inserção em andamento, não mexe em nada: espera.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app import control, settings_store
from app.audit import log as audit
from app.auth.permissions import SYSTEM_PRINCIPAL
from app.obs import local, resolver, scenes
from app.obs.client import ObsError
from app.obs.state import ObsState
from app.obs.switcher import DRY_CUT
from app.programs import service as programs
from app.settings_store import CameraRole, ObsRef

if TYPE_CHECKING:
    from app.services import Services

log = logging.getLogger(__name__)

EVERY_S = 3.0
SOUND_EVERY_S = 30.0


class Keeper:
    def __init__(self, services: Services) -> None:
        self.services = services
        self.problem = ""  # por que a última tentativa não deu certo
        self._seen: tuple | None = None
        self._measured_at = float("-inf")

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.look()
            except ObsError as exc:
                self._failed(str(exc))
            except Exception as exc:  # noqa: BLE001 - tenta de novo na próxima volta
                log.exception("Erro inesperado ao montar o OBS")
                self._failed(str(exc) or type(exc).__name__)
            try:
                await asyncio.wait_for(stop.wait(), EVERY_S)
            except TimeoutError:
                pass

    def _failed(self, problem: str) -> None:
        if problem != self.problem:
            log.warning("Não deu para montar o OBS sozinho: %s", problem)
        self.problem = problem

    def _done(self, text: str) -> None:
        self.services.engine.note(text)
        audit.record(source="automacao", action="montar_obs", result="ok", principal=SYSTEM_PRINCIPAL, detail=text)

    @staticmethod
    def enabled() -> bool:
        return settings_store.automation().montar_sozinho

    def waiting_for(self) -> str:
        """O que está no ar agora e faz esperar ('' = nada)."""
        state = self.services.obs.state
        if state.stream.active:
            return "a transmissão"
        return "a gravação" if state.record.active else ""

    # ------------------------------------------------------------------ ronda
    async def look(self) -> None:
        """Uma volta: olha o que falta e resolve."""
        obs, engine = self.services.obs, self.services.engine
        if not self.enabled():
            return
        if not obs.state.connected:
            self._seen = None
            if obs.refused and await local.renew_password(obs.connection):
                await obs.reconfigure()
                self._done("A senha do OBS mudou e foi lida de novo")
            return
        if engine.busy or engine.airing.mark:
            return
        # só mexe se nada mudou desde a última volta: o OBS pode estar abrindo, ou alguém no meio de uma mudança
        settled, self._seen = self._seen == obs.state.signature, obs.state.signature
        if not settled:
            return
        if not self.waiting_for():
            await self._build()
        await self._listen()
        self.problem = ""

    async def _build(self) -> None:
        services = self.services
        state, roles = services.obs.state, settings_store.roles()
        if roles.cameras and not resolver.cameras(state, roles):
            return  # nenhuma câmera nossa aqui: é uma coleção de cenas de outra coisa
        if not roles.cameras:
            self._adopt_only_scene(state)
        if state.program is None and (camera := resolver.default_camera(state, settings_store.roles())):
            # em modo estúdio, um OBS recém-instalado fica sem cena no ar até alguém clicar em Transição
            await services.switcher.cut(camera, DRY_CUT)
            self._done(f"O OBS estava sem cena no ar: entrou '{camera.name}'")
        if await scenes.incomplete(services.obs):
            self._done(await control.prepare_scenes(services))
        await self._cover_cameras()

    def _adopt_only_scene(self, state: ObsState) -> None:
        roles = settings_store.roles()
        theirs = [scene for scene in state.scenes if resolver.role_of(state, roles, scene) is None]
        if len(theirs) != 1:
            return  # com mais de uma, só quem montou sabe quais são câmeras
        [scene] = theirs
        roles.cameras = [CameraRole(uuid=scene.uuid, nome=scene.name)]
        roles.camera_padrao = ObsRef(uuid=scene.uuid, nome=scene.name)
        settings_store.save(settings_store.KEY_ROLES, roles, changed=("cameras", "camera_padrao"))
        self._done(f"'{scene.name}' ficou como câmera: é a única cena do OBS")

    async def _cover_cameras(self) -> None:
        """Põe o GC em cada câmera uma vez só: quem o tirar dela depois tem a palavra final. Onde ele está, fica por cima."""
        known: list[str] = settings_store.get_raw(settings_store.KEY_GC_PLACED, [])
        for camera in resolver.cameras(self.services.obs.state, settings_store.roles()):
            if camera.uuid not in known:
                if await control.put_gc_on(self.services, [camera]):
                    self._done(f"GC colocado em '{camera.name}'")
                known.append(camera.uuid)
                settings_store.set_raw(settings_store.KEY_GC_PLACED, known)
            if await control.raise_gc(self.services, camera):
                self._done(f"A imagem de '{camera.name}' estava escondendo o GC: ele voltou para cima")

    async def _listen(self) -> None:
        """Mede o som enquanto ele não aparece. Depois de uma medição boa, só mede de novo quem pedir."""
        clock, services = asyncio.get_running_loop().time(), self.services
        measured, state = settings_store.sound(), services.obs.state
        if measured.ok or clock - self._measured_at < SOUND_EVERY_S:
            return
        if state.program in programs.base_scenes(state):
            self._measured_at = clock
            await control.measure_sound(services)
