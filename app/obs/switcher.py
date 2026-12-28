"""Troca de cena feita pelo sistema, sem deixar rastro no OBS do operador.

O jeito pronto do OBS para uma cena entrar com transição própria (a "substituição de transição" da cena) tem um defeito:
se alguém corta no meio dela, a imagem do ar congela. Por isso o sistema escolhe a transição dele, corta e devolve a do
operador. No modo estúdio o OBS também joga a cena que saiu para o preview: o preview do operador é devolvido.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from app.obs.client import ObsError, ObsRequestError
from app.obs.items import shown_sources
from app.obs.service import ObsService
from app.obs.state import ObsState, Scene, parse_scenes
from app.settings_store import TransitionConfig

log = logging.getLogger(__name__)

KINDS = {"fade": "fade_transition", "cut": "cut_transition", "vinheta": "cut_transition"}  # a vinheta esconde um corte seco
SETTLE_S = 5.0  # espera máxima por uma transição que já estava rodando
END_MARGIN_S = 2.0
SWAP_S = 1.0  # espera máxima pela cena que o OBS joga no preview depois de um corte
STABLE_S = 0.2  # tempo sem o OBS mexer no preview para dar a troca por encerrada
UNFREEZE_TRIES = 5
DRY_CUT = TransitionConfig(tipo="cut")


@dataclass
class OperatorSetup:
    """O que é do operador e o sistema muda por um instante em cada troca."""

    transition: str = ""
    duration_ms: int | None = None  # None: ainda não lida (o corte seco não tem duração)
    ours: str = ""  # a transição que o sistema escolheu no lugar
    ours_ms: int | None = None  # e a duração que ele pôs, se pôs
    override: dict[str, Any] = field(default_factory=dict)  # transição própria da cena de destino
    preview: str = ""

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CutResult:
    before: Scene | None  # o que estava no ar no instante do corte
    at: float  # relógio do asyncio na hora do corte


class OperatorTookOver(Exception):
    """Alguém pôs outra cena no ar: o sistema não corta por cima."""

    def __init__(self, scene: Scene | None) -> None:
        super().__init__(f"a cena no ar passou para '{scene.name if scene else '—'}'")


Remember = Callable[[OperatorSetup | None], None]


class Curtain(Protocol):
    """Quem passa a vinheta por cima do corte (o GC)."""

    async def can_wipe(self, leaving: Scene, entering: Scene) -> bool: ...
    async def wipe(self, entering: Scene, given_up: asyncio.Event) -> bool: ...


class Switcher:
    def __init__(self, obs: ObsService, curtain: Curtain | None = None) -> None:
        self.obs, self.curtain = obs, curtain
        self._lock = asyncio.Lock()
        self._running: set[asyncio.Task] = set()
        self._previewed: deque[str] = deque(maxlen=20)  # cenas (uuid) que passaram pelo preview desde o começo da troca
        obs.add_event_listener(self._on_event)

    async def cut(self, scene: Scene, transition: TransitionConfig | None, *, only_from: Scene | None = None,
                  give_back_preview: bool = False, remember: Remember | None = None) -> CutResult:
        """Põe a cena no ar e volta quando a transição termina e tudo do operador foi devolvido.

        `transition=None` usa a que está escolhida no OBS. `only_from` é a cena que tem de estar no ar para o corte
        valer; se for outra, levanta OperatorTookOver sem cortar. `remember` recebe o que é do operador antes de cada
        mudança (e None depois de devolver): guardado em disco, permite consertar depois de uma queda. Se quem pediu
        for cancelado, a troca termina e devolve tudo assim mesmo; só no meio da vinheta, antes do corte, ela para ali.
        """
        given_up = asyncio.Event()
        task = asyncio.create_task(self._cut(scene, transition, only_from, give_back_preview,
                                             remember or (lambda _setup: None), given_up))
        self._running.add(task)
        task.add_done_callback(self._finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            given_up.set()
            raise

    async def idle(self) -> None:
        """Espera terminar a troca que estiver em andamento, nossa ou de outra pessoa."""
        while self._running:
            await asyncio.wait(set(self._running))
        await self._settled()

    def _on_event(self, name: str, data: dict[str, Any]) -> None:
        if name == "CurrentPreviewSceneChanged":
            self._previewed.append(data["sceneUuid"])

    def _finished(self, task: asyncio.Task) -> None:
        self._running.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            log.info("Troca de cena não terminou: %s", error)

    async def _cut(self, scene: Scene, transition: TransitionConfig | None, only_from: Scene | None,
                   give_back_preview: bool, remember: Remember, given_up: asyncio.Event) -> CutResult:
        loop = asyncio.get_running_loop()
        async with self._lock:
            await self._settled()
            self._previewed.clear()
            state = await self.obs.fresh()
            if only_from is not None and state.program != only_from:
                raise OperatorTookOver(state.program)
            if state.program == scene and not state.studio_mode:
                return CutResult(scene, loop.time())
            setup = OperatorSetup(preview=state.preview.uuid if state.preview and give_back_preview else "")
            before, at = state.program, loop.time()
            try:
                steps: list[tuple[str, dict[str, Any]]] = []
                wipe = transition is not None and transition.tipo == "vinheta"
                if wipe and not (self.curtain and before and await self.curtain.can_wipe(before, scene)):
                    wipe, transition = False, transition.model_copy(update={"tipo": "fade"})
                if transition is not None:
                    await self._choose(scene, transition, setup, remember)
                    if transition.tipo == "fade":
                        steps.append(("SetCurrentSceneTransitionDuration", {"transitionDuration": transition.duracao_ms}))
                if wipe and not await self.curtain.wipe(scene, given_up):
                    before = None  # ninguém saiu do ar: não há o que esperar no preview
                    raise ObsError("quem pediu a troca desistiu dela.")
                if only_from is not None and (program := (await self.obs.fresh()).program) != only_from:
                    raise OperatorTookOver(program)
                ended = self.obs.transition_end
                before = await self._ask(*steps, scenes=[scene])
                at = loop.time()
                await self._wait(ended, (transition.duration_s if transition else SETTLE_S) + END_MARGIN_S)
                # no fim o OBS joga ali a que saiu do ar: se passou outra pelo preview, foi o operador que escolheu
                picked = [uuid for uuid in self._previewed if uuid not in (scene.uuid, before.uuid if before else "")]
                if setup.preview and picked:
                    setup.preview = picked[-1]
                    remember(setup)
                # Se alguém cortou no último instante, quem pediu é que decide para onde voltar, a não ser que a pessoa já
                # tenha escolhido outra cena: essa fica, e a imagem tem de ser a dela.
                if only_from is None or before == only_from or (await self.obs.fresh()).program != scene:
                    entered = {scene} if before in (None, state.program) else {scene, before}
                    await self._unfreeze(entered, state.collection, setup, remember)
            finally:
                # com outra coleção de cenas aberta não há o que devolver: fica anotado para quando esta voltar
                if (await self.obs.fresh()).collection == state.collection:
                    await self.give_back(setup, leaving=before, ours=(scene,))
                    remember(None)
            return CutResult(before, at)

    async def _ask(self, *steps: tuple[str, dict[str, Any]], scenes: list[Scene]) -> Scene | None:
        """Pede as cenas, uma atrás da outra, e devolve a que estava no ar logo antes.

        Vai tudo numa viagem só, quase sem espaço para alguém cortar no meio. A leitura é pela lista de cenas porque o OBS
        nunca responde a `GetCurrentProgramScene` se a cena do ar foi apagada no modo estúdio.
        """
        self.obs.detector.expect(*(scene.uuid for scene in scenes))
        cuts = [("SetCurrentProgramScene", {"sceneUuid": scene.uuid}) for scene in scenes]
        replies = await self.obs.batch(*steps, ("GetSceneList", {}), *cuts)
        replies[-1].get()
        return parse_scenes(replies[len(steps)].get())[1]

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

    async def _choose(self, scene: Scene, transition: TransitionConfig, setup: OperatorSetup, remember: Remember) -> None:
        override = await self.obs.call("GetSceneSceneTransitionOverride", sceneUuid=scene.uuid)
        if override["transitionName"]:
            setup.override = {"sceneUuid": scene.uuid, **override}
            remember(setup)
            await self.obs.call("SetSceneSceneTransitionOverride", sceneUuid=scene.uuid, transitionName=None,
                                transitionDuration=None)
        chosen = await self._use(transition.tipo, setup, remember)
        if transition.tipo == "fade":  # a duração é uma só para o OBS todo, e só aparece com o Esmaecer escolhido
            setup.duration_ms, setup.ours_ms = setup.duration_ms or chosen["transitionDuration"], transition.duracao_ms
            remember(setup)

    async def _use(self, kind: str, setup: OperatorSetup, remember: Remember) -> dict[str, Any]:
        """Escolhe uma transição para o sistema, anotando antes qual era a do operador."""
        ours = self.obs.state.transition_of_kind(KINDS[kind])
        if ours is None:
            raise ObsError("O OBS não tem a transição pedida.")
        await self._note(setup)
        setup.ours = ours
        remember(setup)
        return await self._select(ours)

    async def _note(self, setup: OperatorSetup) -> None:
        """Se a transição escolhida no OBS não é mais a que o sistema pôs, quem mexeu foi o operador: é essa que se devolve."""
        now = await self.obs.call("GetCurrentSceneTransition")
        name, ms = now["transitionName"], now["transitionDuration"]
        # a duração ainda pode ser a dele, se o corte parou antes de o sistema pôr a sua
        if name == setup.ours and (setup.ours_ms is None or ms in (None, setup.ours_ms, setup.duration_ms)):
            return
        setup.transition = name
        if ms not in (None, setup.ours_ms):
            setup.duration_ms = ms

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
            if setup.ours:
                await self._note(setup)
                if setup.duration_ms:
                    await self.obs.call("SetCurrentSceneTransitionDuration", transitionDuration=setup.duration_ms)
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

    async def _unfreeze(self, entered: set[Scene], collection: str, setup: OperatorSetup, remember: Remember) -> None:
        """Se alguém cortou no meio da nossa transição, confere se a imagem acompanhou e, se não, conserta.

        No modo estúdio, durante um esmaecer, o OBS diz que trocou, mas a imagem fica na cena que estava entrando (uma das
        `entered`), e repetir o pedido não resolve: é preciso pedir primeiro a que está mesmo na tela e depois a que o
        operador queria. Com o Cortar escolhido o OBS não ignora ninguém: o que o operador pedir daí em diante já vale.
        """
        for _ in range(UNFREEZE_TRIES):
            await self._settled()
            state = await self.obs.fresh()
            if state.collection != collection:
                raise OperatorTookOver(state.program)
            claimed = state.program
            others = [scene for scene in entered if scene != claimed and state.scene_by_uuid(scene.uuid)]
            if claimed is None or not others or (shown := await self.shown(claimed, *others)) == claimed:
                return
            if setup.ours != state.transition_of_kind(KINDS["cut"]):
                await self._use("cut", setup, remember)
                continue  # escolher leva um instante: olha de novo antes de refazer
            log.warning("O OBS diz '%s', mas a imagem é de '%s': refazendo o corte", claimed.name, shown.name)
            ended = self.obs.transition_end
            newest = await self._ask(scenes=[shown, claimed])
            if newest not in (None, claimed):  # o operador escolheu outra neste instante
                await self._ask(scenes=[newest])
            await self._wait(ended, SETTLE_S)
            entered = {*entered, claimed}
        log.warning("A imagem do ar não acompanhou a cena que o OBS informa")

    async def shown(self, *options: Scene) -> Scene:
        """Qual destas cenas está mesmo na tela? O nome que o OBS informa pode mentir; as fontes ativas, não. No empate, a
        primeira."""
        sources = [{s.source.uuid for s in await shown_sources(self.obs, scene.uuid) if s.source.has_video}
                   for scene in options]
        doubtful = sorted(set.union(*sources) - set.intersection(*sources))
        if not doubtful:
            return options[0]
        replies = await self.obs.batch(*(("GetSourceActive", {"sourceUuid": uuid}) for uuid in doubtful))
        active = {uuid for uuid, reply in zip(doubtful, replies, strict=True) if reply.ok and reply.data["videoActive"]}
        matches = [sum((uuid in active) == (uuid in own) for uuid in doubtful) for own in sources]
        return options[matches.index(max(matches))]
