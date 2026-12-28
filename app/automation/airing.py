"""Põe uma cena no ar e volta para a câmera, sem deixar nada pela metade.

Antes de mexer no ar, o que terá de ser desfeito fica guardado no banco (a "marca"). Ela só sai depois que tudo voltou
ao lugar: se a inserção falhar, o serviço parar ou o PC cair, sabe-se o que consertar. Cada coleção de cenas tem a sua: se
alguém abre outra com a inserção no ar, o OBS guarda a primeira assim, e só dá para consertar quando ela for aberta de novo.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from functools import partial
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
LIST_CHECKS, LIST_CHECK_S = 50, 0.02  # para a cena apagada sair da lista do OBS: ele leva até 50 ms, e aqui tem 1 s


class Step(StrEnum):
    PARADA = ""
    ENTRANDO = "entrando no ar"
    NO_AR = "no ar"
    SAINDO = "voltando para a câmera"


@dataclass
class Mark:
    """O que desfazer se a inserção acabar mal."""

    collection: str  # coleção de cenas em que aconteceu
    target: str  # uuid da cena da inserção
    camera: str = ""  # uuid da cena para onde voltar (sem ela, a câmera padrão)
    setup: dict[str, Any] | None = None  # o que é do operador e ainda não foi devolvido (OperatorSetup)
    muted: list[str] = field(default_factory=list)
    preview: str = ""  # uuid da cena que o operador tinha no preview (modo estúdio)

    def here(self, state: ObsState) -> bool:
        """A coleção desta marca está aberta agora? Se foi renomeada, a cena continua com o mesmo uuid."""
        return state.collection == self.collection or state.scene_by_uuid(self.target) is not None


class Airing:
    def __init__(self, obs: ObsService, switcher: Switcher, gc: GcPublisher) -> None:
        self.obs, self.switcher, self.gc = obs, switcher, gc
        self.marks: list[Mark] = []
        self.step = Step.PARADA
        self.target = ""  # uuid da cena da inserção em andamento
        self.reached_air = False  # a última inserção chegou a aparecer
        self.sleep = asyncio.sleep  # substituível nos testes
        self._settling = asyncio.Lock()

    # ------------------------------------------------------------------ marca
    @property
    def mark(self) -> Mark | None:
        """O que falta desfazer na coleção de cenas que está aberta."""
        return next((mark for mark in self.marks if mark.here(self.obs.state)), None)

    def load(self) -> None:
        self.marks = [Mark(**saved) for saved in settings_store.get_raw(settings_store.KEY_INSERTION, [])]

    def _save(self) -> None:
        settings_store.set_raw(settings_store.KEY_INSERTION, [asdict(mark) for mark in self.marks])

    def _add(self, mark: Mark) -> None:
        self.marks.append(mark)
        self._save()

    def _remember(self, mark: Mark, setup: OperatorSetup | None) -> None:
        mark.setup = setup.to_json() if setup else None
        if setup and setup.preview not in ("", mark.target):
            # uma cena do sistema só é do operador se já estava ali antes: no meio, é o OBS que a põe se apagam a da inserção
            if not mark.preview or self._chosen(self.obs.state.scene_by_uuid(setup.preview)):
                mark.preview = setup.preview
        self._save()

    def adopt(self, scene: Scene) -> None:
        """Uma cena do sistema está no ar sem inserção nenhuma: passa a ser algo por desfazer, como as outras."""
        self._add(Mark(self.obs.state.collection, scene.uuid))

    # ---------------------------------------------------------------- inserção
    async def run(self, material: Material, camera: Scene) -> float:
        """Do corte de entrada ao de saída. Devolve os segundos no ar.

        O que sobrar por desfazer (sempre, se levantar exceção ou for cancelada) fica na marca, para o `settle`.
        """
        cfg, scene = settings_store.automation(), material.scene
        self.reached_air, self.step, self.target = False, Step.ENTRANDO, scene.uuid
        mark = Mark(self.obs.state.collection, scene.uuid, camera.uuid, muted=list(material.mute))
        self._add(mark)
        for uuid in material.mute:
            await self.obs.call("SetInputMute", inputUuid=uuid, inputMuted=True)
        await self.gc.set_insertion(True)
        entry = await self.switcher.cut(scene, cfg.transicao_entrada, only_from=camera, give_back_preview=True,
                                        remember=partial(self._remember, mark))
        self.reached_air = True
        if entry.before != camera:  # alguém cortou no último instante: é para lá que se volta
            if self._chosen(entry.before):
                mark.camera = entry.before.uuid
                self._save()
            raise OperatorTookOver(entry.before)
        await self._check_picture(scene, camera)
        self.step = Step.NO_AR
        await self._hold(material, entry.at, cfg.transicao_saida.duration_s)
        self.step = Step.SAINDO
        try:
            leave = await self.switcher.cut(camera, cfg.transicao_saida, only_from=scene, give_back_preview=True,
                                            remember=partial(self._remember, mark))
        except OperatorTookOver:  # passou inteira: quem cortou na hora da volta fica com a cena dele, e ela conta como exibida
            return asyncio.get_running_loop().time() - entry.at
        if leave.before != scene and self._chosen(leave.before):
            with suppress(OperatorTookOver):  # se ele já escolheu outra, vale a última
                await self.switcher.cut(leave.before, DRY_CUT, only_from=camera)
        return leave.at - entry.at

    def _chosen(self, scene: Scene | None) -> bool:
        """A cena está no ar porque alguém quis? As do sistema, não: o OBS as põe quando apagam a que estava no ar."""
        return scene is not None and resolver.role_of(self.obs.state, settings_store.roles(), scene) not in resolver.SYSTEM_ROLES

    async def _check_picture(self, scene: Scene, camera: Scene) -> None:
        state = await self.obs.fresh()
        if state.program != scene:
            raise OperatorTookOver(state.program)
        if await self.switcher.shown(scene, camera) != scene:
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
        """Depois da inserção, tenha acabado como for: tira-a do ar e devolve tudo. Devolve a câmera, se precisou cortar.

        `camera` manda voltar para uma específica. Se não der (OBS fechado, por exemplo), levanta a exceção e a marca
        continua, para tentar de novo. O que ficou noutra coleção de cenas espera ela ser aberta.
        """
        async with self._settling:
            try:
                if not self.marks:
                    return None
                self.step = Step.SAINDO
                await self.switcher.idle()  # o corte que estava no meio termina primeiro
                await self.obs.fresh()
                back = await self._undo(mark, camera) if (mark := self.mark) else None
                await self.gc.set_insertion(False)
                return back
            finally:
                self.step = Step.PARADA

    async def _undo(self, mark: Mark, camera: Scene | None) -> Scene | None:
        back = await self._off_air(mark, camera)
        for uuid in mark.muted:  # antes do resto: quem cortou para outra câmera pode estar sem o microfone dela
            try:
                await self.obs.call("SetInputMute", inputUuid=uuid, inputMuted=False)
            except ObsRequestError as exc:  # a fonte pode ter sido apagada
                log.warning("Não deu para religar o som de uma fonte: %s", exc)
        if mark.setup:
            state = self.obs.state
            ours = (state.scene_by_uuid(mark.target), state.scene_by_uuid(mark.camera), back)
            await self.switcher.give_back(OperatorSetup(**mark.setup), ours=ours)
        swapping, found = back is None, True  # se quem cortou não fomos nós agora, o preview ainda pode mudar
        while found:  # só termina quando não está em lugar nenhum: um clique duplo em Transição a traz de volta ao ar
            found = await self._clear_preview(mark, swapping=swapping)
            if again := await self._off_air(mark, camera):
                back, found = again, True
            state, swapping = self.obs.state, False
            found = found or bool(state.preview and state.preview.uuid in self._remains(state, mark))
        if mark.here(self.obs.state):
            self.marks.remove(mark)
            self._save()
        return back

    @staticmethod
    def _remains(state: ObsState, mark: Mark) -> set[str]:
        """Cenas (uuid) que, no ar ou no preview, são resto da inserção: a dela. Se alguém a apagou, o OBS pôs no lugar a
        vizinha da lista; sendo uma do sistema (o GC é só um letreiro num fundo preto), não foi escolha de ninguém."""
        if not mark.here(state):
            return set()
        if state.scene_by_uuid(mark.target):
            return {mark.target}
        roles = settings_store.roles()
        ours = (resolver.system_scene(state, roles, role) for role in resolver.SYSTEM_ROLES)
        return {mark.target, *(scene.uuid for scene in ours if scene)}

    async def _off_air(self, mark: Mark, camera: Scene | None) -> Scene | None:
        """Se a inserção está no ar, corta para a câmera (e diz qual foi)."""
        state = await self._sure(mark)
        # no modo estúdio, apagada a cena do ar, a imagem dela continua na tela sem cena nenhuma constar no ar
        if (state.program.uuid if state.program else mark.target) not in self._remains(state, mark):
            return None
        back = camera or self._way_back(state, mark)
        await self.switcher.cut(back, DRY_CUT, give_back_preview=True)
        await self.gc.stop_wipe()  # interrompida logo depois de entrar, a vinheta ainda cobriria a câmera
        return back

    async def _sure(self, mark: Mark) -> ObsState:
        """O estado, com a lista de cenas certa. Apagada no OBS a cena da inserção, a vizinha entra no lugar dela, no ar ou no
        preview, antes de a apagada sair da lista: com uma cena do sistema que não estava ali e a da inserção ainda na lista,
        espera para saber se alguém a escolheu."""
        for _ in range(LIST_CHECKS):
            state = await self.obs.fresh()
            preview = state.preview if state.preview and state.preview.uuid != mark.preview else None
            replaced = any(scene and scene.uuid != mark.target and not self._chosen(scene) for scene in (state.program, preview))
            if not (replaced and state.scene_by_uuid(mark.target)):
                break
            await asyncio.sleep(LIST_CHECK_S)
        return state

    async def _clear_preview(self, mark: Mark, *, swapping: bool) -> bool:
        """Quem corta no modo estúdio deixa no preview a cena que saiu do ar. Se for a da inserção, o próximo clique em
        Transição poria no ar uma notícia velha: no lugar dela fica o que estaria ali se a inserção não tivesse existido."""
        remains = self._remains(self.obs.state, mark)

        def instead(state: ObsState) -> Scene | None:
            camera = state.scene_by_uuid(mark.camera) or resolver.default_camera(state, settings_store.roles())
            if camera is not None and camera != state.program:
                return camera
            before = state.scene_by_uuid(mark.preview)
            return before if before and before.uuid not in remains else state.program

        return await self.switcher.clean_preview(remains, instead, swapping=swapping)

    @staticmethod
    def _way_back(state: ObsState, mark: Mark) -> Scene:
        camera = state.scene_by_uuid(mark.camera) or resolver.default_camera(state, settings_store.roles())
        if camera is None:
            raise ObsError("nenhuma câmera para voltar: escolha as câmeras em Automação")
        return camera
