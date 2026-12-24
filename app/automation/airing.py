"""Põe uma cena no ar e volta para a câmera, sem deixar nada pela metade.

Antes de mexer no ar, o que terá de ser desfeito fica guardado no banco (a "marca"). Ela só sai depois que tudo voltou
ao lugar: se a inserção falhar, o serviço parar ou o PC cair, sabe-se o que consertar.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

from app import settings_store
from app.automation.content import Material, MaterialError
from app.obs import media, resolver
from app.obs.client import ObsError, ObsRequestError
from app.obs.gc import GcPublisher
from app.obs.service import ObsService
from app.obs.state import ObsState, Scene
from app.obs.switcher import DRY_CUT, OperatorSetup, OperatorTookOver, Switcher

log = logging.getLogger(__name__)

VIDEO_START_S = 2.0  # tolerância para o vídeo começar a tocar
VIDEO_CHECK_S = 0.5
VIDEO_END_MARGIN_S = 0.15  # a volta termina um pouco antes do último quadro


class Step(StrEnum):
    PARADA = ""
    ENTRANDO = "entrando no ar"
    NO_AR = "no ar"
    SAINDO = "voltando para a câmera"


@dataclass
class Mark:
    """O que desfazer se a inserção acabar mal."""

    target: str  # uuid da cena da inserção
    camera: str  # uuid da cena para onde voltar
    setup: dict[str, Any] | None = None  # o que é do operador e ainda não foi devolvido (OperatorSetup)
    muted: list[str] = field(default_factory=list)
    preview: str = ""  # uuid da cena que o operador tinha no preview (modo estúdio)


class Airing:
    def __init__(self, obs: ObsService, switcher: Switcher, gc: GcPublisher) -> None:
        self.obs, self.switcher, self.gc = obs, switcher, gc
        self.mark: Mark | None = None
        self.step = Step.PARADA
        self.reached_air = False  # a última inserção chegou a aparecer
        self.sleep = asyncio.sleep  # substituível nos testes
        self._settling = asyncio.Lock()

    # ------------------------------------------------------------------ marca
    def load(self) -> None:
        saved = settings_store.get_raw(settings_store.KEY_INSERTION)
        self.mark = Mark(**saved) if saved else None

    def _save(self) -> None:
        settings_store.set_raw(settings_store.KEY_INSERTION, asdict(self.mark) if self.mark else None)

    def _remember(self, setup: OperatorSetup | None) -> None:
        if self.mark is not None:
            self.mark.setup = setup.to_json() if setup else None
            if setup and setup.preview not in ("", self.mark.target):
                self.mark.preview = setup.preview
            self._save()

    # ---------------------------------------------------------------- inserção
    async def run(self, material: Material, camera: Scene) -> float:
        """Do corte de entrada ao de saída. Devolve os segundos no ar.

        Se levantar exceção (ou for cancelada), a marca fica: é preciso chamar `settle`.
        """
        cfg, scene = settings_store.automation(), material.scene
        self.reached_air, self.step = False, Step.ENTRANDO
        self.mark = Mark(scene.uuid, camera.uuid, muted=list(material.mute))
        self._save()
        for uuid in material.mute:
            await self.obs.call("SetInputMute", inputUuid=uuid, inputMuted=True)
        await self.gc.set_insertion(True)
        entry = await self.switcher.cut(scene, cfg.transicao_entrada, only_from=camera, give_back_preview=True,
                                        remember=self._remember)
        self.reached_air = True
        if entry.before != camera:  # alguém cortou no último instante: é para lá que se volta
            self.mark.camera = entry.before.uuid
            self._save()
            raise OperatorTookOver(entry.before)
        await self._check_picture(scene, camera)
        self.step = Step.NO_AR
        await self._hold(material, entry.at, cfg.transicao_saida.duration_s)
        self.step = Step.SAINDO
        leave = await self.switcher.cut(camera, cfg.transicao_saida, only_from=scene, give_back_preview=True,
                                        remember=self._remember)
        if leave.before != scene:
            await self.switcher.cut(leave.before, DRY_CUT)
        await self._clear_preview(self.mark, swapping=False)
        await self._tidy()
        return leave.at - entry.at

    async def _check_picture(self, scene: Scene, camera: Scene) -> None:
        state = await self.obs.fresh()
        if state.program != scene:
            raise OperatorTookOver(state.program)
        if not await self.switcher.on_screen(scene, instead_of=camera):
            raise ObsError("a imagem no ar não acompanhou a troca de cena. Se a opção 'Duplicar fontes' do modo estúdio "
                           "estiver ligada, desligue-a")

    async def _hold(self, material: Material, at: float, fade_s: float) -> None:
        clock, end = asyncio.get_running_loop().time, at + material.seconds
        if not material.video:
            await self.sleep(max(end - clock(), 0))
            return
        deadline = clock() + VIDEO_START_S
        while not (now := await media.playback(self.obs, material.video)).playing:
            if clock() > deadline:
                raise MaterialError("o vídeo não começou a tocar no ar")
            await self.sleep(0.05)
        # começa a voltar um pouco antes do fim: o esmaecer acontece sobre os últimos quadros
        end = min(end, clock() + now.left_s - fade_s - VIDEO_END_MARGIN_S)
        while (left := end - clock()) > 0:
            await self.sleep(min(left, VIDEO_CHECK_S))
            if end - clock() > VIDEO_CHECK_S and not (await media.playback(self.obs, material.video)).playing:
                raise MaterialError("o vídeo parou no meio")

    # ---------------------------------------------------------------- conserto
    async def settle(self, camera: Scene | None = None) -> Scene | None:
        """Depois de um fim anormal: tira a inserção do ar e devolve tudo. Devolve a câmera, se precisou cortar.

        `camera` manda voltar para uma específica. Se não der (OBS fechado, por exemplo), levanta a exceção e a marca
        continua, para tentar de novo.
        """
        async with self._settling:
            mark, self.step = self.mark, Step.PARADA
            if mark is None:
                return None
            await self.switcher.idle()  # o corte que estava no meio termina primeiro
            back = await self._off_air(mark, camera)
            if mark.setup:
                state = self.obs.state
                ours = (state.scene_by_uuid(mark.target), state.scene_by_uuid(mark.camera), back)
                await self.switcher.give_back(OperatorSetup(**mark.setup), ours=ours)
            swapping, found = back is None, True  # se quem cortou foi outro, o preview ainda pode mudar
            while found:  # só termina quando não está em lugar nenhum: um clique duplo em Transição a traz de volta ao ar
                found = await self._clear_preview(mark, swapping=swapping)
                if again := await self._off_air(mark, camera):
                    back, found = again, True
                swapping = False
            await self._tidy()
            return back

    async def _off_air(self, mark: Mark, camera: Scene | None) -> Scene | None:
        """Se a cena da inserção está no ar, corta para a câmera (e diz qual foi)."""
        state = await self.obs.fresh()
        if state.program is None or state.program.uuid != mark.target:
            return None
        back = camera or self._way_back(state, mark)
        await self.switcher.cut(back, DRY_CUT, give_back_preview=True)
        return back

    async def _clear_preview(self, mark: Mark, *, swapping: bool) -> bool:
        """Quem corta no modo estúdio deixa no preview a cena que saiu do ar. Se for a da inserção, o próximo clique em
        Transição poria no ar uma notícia velha: no lugar dela fica o que estaria ali se a inserção não tivesse existido."""
        def instead(state: ObsState) -> Scene | None:
            camera = state.scene_by_uuid(mark.camera) or resolver.default_camera(state, settings_store.roles())
            if camera is not None and camera != state.program:
                return camera
            return state.scene_by_uuid(mark.preview) or state.program

        return await self.switcher.clean_preview({mark.target}, instead, swapping=swapping)

    @staticmethod
    def _way_back(state: ObsState, mark: Mark) -> Scene:
        camera = state.scene_by_uuid(mark.camera) or resolver.default_camera(state, settings_store.roles())
        if camera is None:
            raise ObsError("nenhuma câmera para voltar: escolha as câmeras em Automação")
        return camera

    async def _tidy(self) -> None:
        assert self.mark is not None
        for uuid in self.mark.muted:
            try:
                await self.obs.call("SetInputMute", inputUuid=uuid, inputMuted=False)
            except ObsRequestError as exc:  # a fonte pode ter sido apagada
                log.warning("Não deu para religar o som de uma fonte: %s", exc)
        await self.gc.set_insertion(False)
        self.mark, self.step = None, Step.PARADA
        self._save()
