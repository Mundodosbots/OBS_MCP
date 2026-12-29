"""Serviço do OBS: mantém a conexão, lê o estado a cada segundo e avisa quem precisa saber.

O estado vem sempre da leitura. Os avisos do OBS servem só para ler na hora, porque nem toda troca de cena avisa:
se alguém corta no meio de uma transição, o aviso de troca nunca chega.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from app import settings_store
from app.config import get_settings
from app.obs import state as st
from app.obs.client import (
    EVENTS,
    EVENTS_METERS,
    NOT_READY,
    ObsAuthError,
    ObsClient,
    ObsError,
    ObsOffline,
    ObsRequestError,
    Reply,
)
from app.obs.manual_detector import ManualChange, ManualDetector
from app.obs.resolver import sync_roles
from app.programs.service import sync_scenes
from app.tasks import BackgroundTasks

log = logging.getLogger(__name__)

RETRY_S, RETRY_AUTH_S = 2.0, 15.0
NOT_READY_WAIT_S = 5.0
STUCK_S = 60.0  # abrir ou trocar de coleção leva segundos
NOT_YET = "O OBS ainda não respondeu."
STUCK = "O OBS travou ao trocar de coleção de cenas. Feche e abra o OBS."


@dataclass(frozen=True)
class Connection:
    host: str
    port: int
    password: str


def effective_connection() -> Connection:
    env, saved = get_settings(), settings_store.system()
    return Connection(saved.obs_host or env.obs_host, saved.obs_port or env.obs_port, saved.obs_password or env.obs_password)


StateListener = Callable[[st.ObsState, st.ObsState], Awaitable[None] | None]
ManualListener = Callable[[ManualChange], Awaitable[None] | None]
EventListener = Callable[[str, dict[str, Any]], None]


class ObsService:
    def __init__(self) -> None:
        self.state = st.ObsState(error=NOT_YET)
        self.detector = ManualDetector()
        self.version = ""
        self.refused = False  # o OBS está aberto, mas recusou a senha
        self.connection = effective_connection()
        self.in_transition = False
        self.transition_end = asyncio.Event()  # trocado por um novo a cada transição que termina
        self._client: ObsClient | None = None
        self._tasks = BackgroundTasks()
        self._started = False
        self._wake = asyncio.Event()
        self._refresh_lock = asyncio.Lock()
        self._meters_lock = asyncio.Lock()
        self._levels: dict[str, float] = {}
        self._signature: tuple | None = None
        self._loading_since: float | None = None
        self._state_listeners: list[StateListener] = []
        self._manual_listeners: list[ManualListener] = []
        self._event_listeners: list[EventListener] = []

    def add_state_listener(self, listener: StateListener) -> None:
        self._state_listeners.append(listener)

    def add_manual_listener(self, listener: ManualListener) -> None:
        self._manual_listeners.append(listener)

    def add_event_listener(self, listener: EventListener) -> None:
        self._event_listeners.append(listener)

    # --------------------------------------------------------------- conexão
    async def start(self) -> None:
        self._started = True
        self._tasks.spawn(self._run(), "obs-conexao")

    async def stop(self) -> None:
        self._started = False
        await self._tasks.cancel()

    async def reconfigure(self) -> None:
        """Aplica endereço, porta e senha trocados na tela Sistema e espera o resultado da primeira tentativa."""
        new = effective_connection()
        if new == self.connection and self.state.connected:
            return
        self.connection = new
        if not self._started:
            return
        await self.stop()
        trying = st.ObsState(error=NOT_YET)
        await self._publish(trying)
        await self.start()
        with suppress(TimeoutError):
            async with asyncio.timeout(2 * get_settings().obs_timeout_s):
                while self.state is trying:
                    await asyncio.sleep(0.05)

    async def _run(self) -> None:
        timeout_s = get_settings().obs_timeout_s
        while True:
            conn, pause = self.connection, RETRY_S
            try:
                self._client = await ObsClient.open(conn.host, conn.port, conn.password, timeout_s=timeout_s,
                                                    on_event=self._on_event)
                self.refused = False
                await self._follow(self._client)
                raise ObsOffline("O OBS foi fechado ou a conexão com ele caiu.")
            except ObsError as exc:
                self.refused = isinstance(exc, ObsAuthError)
                await self._publish(self._unavailable(exc))
                if self.refused:
                    pause = RETRY_AUTH_S
            except Exception as exc:  # noqa: BLE001 - o serviço tem de continuar tentando
                log.exception("Erro inesperado ao acompanhar o OBS")
                await self._publish(st.ObsState(error=f"Erro inesperado ao falar com o OBS: {exc}"))
            finally:
                client, self._client = self._client, None
                if client is not None:
                    await client.close()
            await asyncio.sleep(pause)

    async def _follow(self, client: ObsClient) -> None:
        """Lê o estado enquanto a conexão durar: a cada segundo, e na hora quando o OBS avisa de algo."""
        self.in_transition = False
        self.version = (await client.request("GetVersion", {})).get()["obsVersion"]
        interval = get_settings().obs_poll_interval_s
        while client.is_open:
            self._wake.clear()
            await self.refresh()
            try:
                await asyncio.wait_for(self._wake.wait(), interval)
            except TimeoutError:
                pass

    def _on_event(self, name: str, data: dict[str, Any]) -> None:
        if name == "InputVolumeMeters":
            for item in data["inputs"]:
                # de cada canal vêm: média, pico depois do volume e do mudo, pico antes deles
                peaks = [channel[1] for channel in item["inputLevelsMul"]]
                if peaks:  # webcam sem microfone aparece aqui sem canal nenhum
                    self._levels[item["inputUuid"]] = max(*peaks, self._levels.get(item["inputUuid"], 0.0))
            return
        if name == "SceneTransitionStarted":
            self.in_transition = True
        elif name in ("SceneTransitionEnded", "CurrentSceneCollectionChanged"):  # a transição some com a coleção, sem aviso
            self.in_transition = False
            self.transition_end.set()
            self.transition_end = asyncio.Event()
        for listener in self._event_listeners:
            listener(name, data)
        self._wake.set()

    # ---------------------------------------------------------------- estado
    async def refresh(self) -> st.ObsState:
        """Lê o OBS agora. Sem conexão, devolve o estado desconectado com o motivo."""
        client = self._client
        if client is None or not client.is_open:
            return self.state
        async with self._refresh_lock:
            try:
                state = st.read_state(await client.batch(st.STATE_REQUESTS))
                self._loading_since = None
            except ObsError as exc:
                state = self._unavailable(exc)
        await self._publish(state)
        return state

    def _unavailable(self, exc: ObsError) -> st.ObsState:
        """O estado quando não deu para ler o OBS. Ele às vezes trava ao trocar de coleção e responde "ainda não" para sempre:
        depois de um minuto, é isso que se diz."""
        if not (isinstance(exc, ObsRequestError) and exc.code == NOT_READY):
            self._loading_since = None
            return st.ObsState(error=str(exc))
        now = asyncio.get_running_loop().time()
        self._loading_since = self._loading_since or now
        return st.ObsState(error=STUCK if now - self._loading_since > STUCK_S else str(exc), loading=True)

    async def fresh(self) -> st.ObsState:
        """O mesmo que `refresh`, mas sem conexão levanta ObsOffline."""
        state = await self.refresh()
        if not state.connected:
            raise ObsOffline(state.error or "Sem conexão com o OBS.")
        return state

    async def _publish(self, state: st.ObsState) -> None:
        previous, self.state = self.state, state
        change = None
        if state.connected:
            if not previous.connected:
                log.info("OBS conectado (versão %s, coleção de cenas '%s')", self.version, state.collection)
            if state.signature != self._signature:
                self._signature = state.signature
                await _notify(sync_roles, state)
                await _notify(sync_scenes, state)
            change = self.detector.observe(state.program, state.collection)
        else:
            if previous.connected or previous.error != state.error:
                log.warning("OBS desconectado: %s", state.error)
            self._signature = None
            self.detector.reset()
        if change is not None:
            log.warning("Intervenção manual: %s", change.description)
            for listener in self._manual_listeners:
                await _notify(listener, change)
        for listener in self._state_listeners:
            await _notify(listener, previous, state)

    # -------------------------------------------------------------- comandos
    def _connected(self) -> ObsClient:
        if self._client is None or not self._client.is_open:
            raise ObsOffline(self.state.error or "Sem conexão com o OBS.")
        return self._client

    async def call(self, request: str, **data: Any) -> dict[str, Any]:
        return (await self.batch((request, data)))[0].get()

    async def batch(self, *requests: tuple[str, dict[str, Any]]) -> list[Reply]:
        """Faz os pedidos na ordem, numa viagem só. Se o OBS está abrindo ou trocando de coleção, espera um pouco."""
        deadline = asyncio.get_running_loop().time() + NOT_READY_WAIT_S
        while True:
            replies = await self._connected().batch(list(requests))
            if replies[0].code != NOT_READY or asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.3)
        if any(not name.startswith("Get") for name, _ in requests):
            self._wake.set()
        return replies

    async def levels(self, seconds: float = 1.5) -> dict[str, float]:
        """Maior nível (0 a 1) de cada fonte que mandou som durante a medição, já com volume e mudo aplicados. Silêncio também
        é som mandado (0): quem não aparece aqui não manda nada ou não está no ar."""
        async with self._meters_lock:
            client = self._connected()
            self._levels = {}
            await client.subscribe(EVENTS | EVENTS_METERS)
            try:
                await asyncio.sleep(seconds)
            finally:
                if client.is_open:
                    await client.subscribe(EVENTS)
            return dict(self._levels)


async def _notify(listener: Callable[..., Any], *args: Any) -> None:
    try:
        result = listener(*args)
        if inspect.isawaitable(result):
            await result
    except Exception:  # noqa: BLE001 - um interessado com defeito não atrapalha os outros
        log.exception("Erro ao avisar sobre o estado do OBS")
