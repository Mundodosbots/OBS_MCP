"""Troca de cena feita pelo sistema, sem deixar rastro no OBS do operador.

O jeito pronto do OBS para uma cena entrar com transição própria (a "substituição de transição" da cena) tem um defeito:
se alguém corta no meio dela, a imagem do ar congela. Por isso o sistema escolhe a transição dele, corta e devolve a do
operador. No modo estúdio o OBS também joga a cena que saiu para o preview: o preview do operador é devolvido.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

from app.obs.client import ObsError, ObsRequestError
from app.obs.items import shown_sources
from app.obs.service import ObsService
from app.obs.state import ObsState, Scene
from app.settings_store import TransitionConfig

log = logging.getLogger(__name__)

KINDS = {"fade": "fade_transition", "cut": "cut_transition"}
SETTLE_S = 5.0  # espera máxima por uma transição que já estava rodando
END_MARGIN_S = 2.0
SWAP_S = 1.0  # espera máxima pela cena que o OBS joga no preview depois de um corte
STABLE_S = 0.2  # tempo sem o OBS mexer no preview para dar a troca por encerrada
DRY_CUT = TransitionConfig(tipo="cut")


@dataclass
class OperatorSetup:
    """O que é do operador e o sistema muda por um instante em cada troca."""

    transition: str = ""
    ours: str = ""  # a transição que o sistema escolheu no lugar
    duration_ms: int | None = None  # None: ainda não lida (o corte seco não tem duração)
    override: dict[str, Any] = field(default_factory=dict)  # transição própria da cena de destino
    preview: str = ""

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CutResult:
    before: Scene  # o que estava no ar no instante do corte
    at: float  # relógio do asyncio na hora do corte


class OperatorTookOver(Exception):
    """Alguém pôs outra cena no ar: o sistema não corta por cima."""

    def __init__(self, scene: Scene | None) -> None:
        super().__init__(f"a cena no ar passou para '{scene.name if scene else '—'}'")


Remember = Callable[[OperatorSetup | None], None]


class Switcher:
    def __init__(self, obs: ObsService) -> None:
        self.obs = obs
        self._lock = asyncio.Lock()
        self._running: set[asyncio.Task] = set()

    async def cut(self, scene: Scene, transition: TransitionConfig | None, *, only_from: Scene | None = None,
                  give_back_preview: bool = False, remember: Remember | None = None) -> CutResult:
        """Põe a cena no ar e volta quando a transição termina e tudo do operador foi devolvido.

        `transition=None` usa a que está escolhida no OBS. `only_from` é a cena que tem de estar no ar para o corte
        valer; se for outra, levanta OperatorTookOver sem cortar. `remember` recebe o que é do operador antes de cada
        mudança (e None depois de devolver): guardado em disco, permite consertar depois de uma queda. Se quem pediu
        for cancelado, a troca termina e devolve tudo assim mesmo.
        """
        task = asyncio.create_task(self._cut(scene, transition, only_from, give_back_preview,
                                             remember or (lambda _setup: None)))
        self._running.add(task)
        task.add_done_callback(self._finished)
        return await asyncio.shield(task)

    async def idle(self) -> None:
        """Espera terminar a troca que estiver em andamento."""
        while self._running:
            await asyncio.wait(set(self._running))

    def _finished(self, task: asyncio.Task) -> None:
        self._running.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            log.info("Troca de cena não terminou: %s", error)

    async def _cut(self, scene: Scene, transition: TransitionConfig | None, only_from: Scene | None,
                   give_back_preview: bool, remember: Remember) -> CutResult:
        loop = asyncio.get_running_loop()
        async with self._lock:
            await self._settled()
            state = await self.obs.fresh()
            if state.program == scene and not state.studio_mode:
                return CutResult(scene, loop.time())
            setup = OperatorSetup(preview=state.preview.uuid if state.preview and give_back_preview else "")
            before, at = state.program, loop.time()
            try:
                steps: list[tuple[str, dict[str, Any]]] = [("GetCurrentProgramScene", {})]
                if transition is not None:
                    await self._choose(scene, transition, setup, state.transition, remember)
                    if transition.tipo == "fade":
                        steps.append(("SetCurrentSceneTransitionDuration", {"transitionDuration": transition.duracao_ms}))
                if only_from is not None and (program := (await self.obs.fresh()).program) != only_from:
                    raise OperatorTookOver(program)
                self.obs.detector.expect(scene.uuid)
                ended = self.obs.transition_end
                replies = await self.obs.batch(*steps, ("SetCurrentProgramScene", {"sceneUuid": scene.uuid}))
                replies[-1].get()
                was = replies[0].get()
                before, at = Scene(was["currentProgramSceneUuid"], was["currentProgramSceneName"]), loop.time()
                await self._wait(ended, (transition.duration_s if transition else SETTLE_S) + END_MARGIN_S)
                await self._unfreeze(scene)
            finally:
                await self.give_back(setup, leaving=before, ours=(scene,))
                remember(None)
            return CutResult(before, at)

    @staticmethod
    async def _wait(ended: asyncio.Event, timeout_s: float) -> None:
        try:
            await asyncio.wait_for(ended.wait(), timeout_s)
        except TimeoutError:
            log.warning("O OBS não avisou o fim da transição em %.1f s", timeout_s)

    async def _settled(self) -> None:
        """Espera terminar a transição que já estava rodando: no modo estúdio, um corte no meio dela é ignorado."""
        if self.obs.in_transition:
            await self._wait(self.obs.transition_end, SETTLE_S)

    async def _choose(self, scene: Scene, transition: TransitionConfig, setup: OperatorSetup, operator: str,
                      remember: Remember) -> None:
        ours = self.obs.state.transition_of_kind(KINDS[transition.tipo])
        if ours is None:
            raise ObsError("O OBS não tem a transição pedida.")
        override = await self.obs.call("GetSceneSceneTransitionOverride", sceneUuid=scene.uuid)
        setup.transition, setup.ours = operator, ours
        if override["transitionName"]:
            setup.override = {"sceneUuid": scene.uuid, **override}
        remember(setup)
        if setup.override:
            await self.obs.call("SetSceneSceneTransitionOverride", sceneUuid=scene.uuid, transitionName=None,
                                transitionDuration=None)
        chosen = await self._select(ours)
        if transition.tipo == "fade":  # a duração é uma só para o OBS todo, e só aparece com o Esmaecer escolhido
            setup.duration_ms = chosen["transitionDuration"]
            remember(setup)

    async def _select(self, name: str) -> dict[str, Any]:
        """Escolhe a transição. O OBS troca com atraso e ignora o pedido, calado, se houver uma rodando: insiste."""
        deadline = asyncio.get_running_loop().time() + SETTLE_S
        while True:
            current = await self.obs.call("GetCurrentSceneTransition")
            if current["transitionName"] == name:
                return current
            if asyncio.get_running_loop().time() > deadline:
                raise ObsError(f"O OBS não aceitou escolher a transição '{name}'.")
            await self.obs.call("SetCurrentSceneTransition", transitionName=name)
            await asyncio.sleep(0.05)

    async def give_back(self, setup: OperatorSetup, *, leaving: Scene | None = None,
                        ours: Iterable[Scene | None] = ()) -> None:
        """Devolve transição, duração, substituição da cena e preview. O que o operador trocou nesse meio-tempo fica.

        `leaving` é a cena que saiu do ar agora e `ours`, as outras que o corte pode ter deixado no preview.
        """
        await self._settled()
        try:
            if setup.override:
                await self.obs.call("SetSceneSceneTransitionOverride", **setup.override)
        except ObsRequestError as exc:  # a cena pode ter sido apagada
            log.warning("Não deu para devolver a transição própria da cena: %s", exc)
        try:
            if setup.duration_ms:
                await self.obs.call("SetCurrentSceneTransitionDuration", transitionDuration=setup.duration_ms)
            if setup.transition and (await self.obs.call("GetCurrentSceneTransition"))["transitionName"] == setup.ours:
                await self._select(setup.transition)
        except ObsRequestError as exc:
            log.warning("Não deu para devolver a transição '%s': %s", setup.transition, exc)
        if setup.preview:
            wrong = {scene.uuid for scene in (leaving, *ours) if scene} - {setup.preview}
            await self.clean_preview(wrong, lambda state: state.scene_by_uuid(setup.preview),
                                     swapping=leaving is not None and leaving.uuid in wrong)

    async def clean_preview(self, wrong: set[str], right: Callable[[ObsState], Scene | None], *, swapping: bool) -> bool:
        """Se o preview estiver com uma das cenas `wrong` (uuid), põe a `right` no lugar. Diz se precisou.

        `swapping`: alguém acabou de cortar, e o OBS joga no preview a cena que saiu do ar, antes ou depois de avisar o fim
        da transição: espera isso. Qualquer outra cena que esteja lá foi escolhida por alguém e fica.
        """
        await self._settled()
        clock, found = asyncio.get_running_loop().time, False
        give_up, quiet = clock() + SETTLE_S, clock() + (SWAP_S if swapping else STABLE_S)
        while clock() < quiet:
            state = await self.obs.refresh()
            if state.preview is None:  # modo estúdio desligado
                break
            if state.preview.uuid in wrong and (scene := right(state)):
                if clock() > give_up:
                    raise ObsError("O OBS não aceitou trocar a cena do preview.")
                await self.obs.call("SetCurrentPreviewScene", sceneUuid=scene.uuid)
                found, quiet = True, clock() + STABLE_S
            await asyncio.sleep(0.05)
        return found

    async def _unfreeze(self, target: Scene) -> None:
        """Se alguém cortou no meio da nossa transição, confere se a imagem acompanhou e, se não, conserta.

        No modo estúdio o OBS diz que trocou, mas a imagem continua na cena anterior, e repetir o pedido não resolve:
        é preciso pedir primeiro a cena que está mesmo na tela e depois a que o operador queria.
        """
        await self._settled()
        claimed = (await self.obs.fresh()).program
        if claimed is None or claimed == target or await self.on_screen(claimed, instead_of=target):
            return
        log.warning("O OBS ignorou o corte para '%s' no meio da transição; refazendo", claimed.name)
        self.obs.detector.expect(target.uuid, claimed.uuid)
        for scene in (target, claimed):
            ended = self.obs.transition_end
            await self.obs.call("SetCurrentProgramScene", sceneUuid=scene.uuid)
            await self._wait(ended, SETTLE_S)

    async def on_screen(self, scene: Scene, *, instead_of: Scene) -> bool:
        """A imagem do ar é mesmo a de `scene`? O nome que o OBS informa pode mentir; as fontes ativas, não."""
        wanted, other = [{s.source.uuid for s in await shown_sources(self.obs, uuid) if s.source.has_video}
                         for uuid in (scene.uuid, instead_of.uuid)]

        async def any_active(uuids: set[str]) -> bool:
            replies = await self.obs.batch(*(("GetSourceActive", {"sourceUuid": uuid}) for uuid in uuids))
            return any(r.ok and r.data["videoActive"] for r in replies)

        if wanted - other and not await any_active(wanted - other):
            return False
        return not (other - wanted and await any_active(other - wanted))
