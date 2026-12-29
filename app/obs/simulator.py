"""OBS de mentira para os testes e para conhecer o painel sem o OBS (`python -m app simulador`).

Reproduz o que foi medido no OBS 32.2.2 (obs-websocket 5.7.4), inclusive as esquisitices que pegam o sistema:
o aviso de troca só chega no fim da transição e nunca chega se ela for interrompida; no modo estúdio um corte no meio
de um esmaecer é ignorado na imagem, embora o OBS diga que trocou; a "substituição de transição" congela a imagem quando
interrompida; escolher transição tem efeito atrasado; vídeo fora do ar não informa duração; cada coleção de cenas guarda o
que estava no ar; apagada a cena do ar, entra a vizinha (e a lista ainda mostra a apagada por um instante) ou, no modo
estúdio, a imagem dela fica sem nenhuma cena no ar; fonte apagada por pedido continua nas cenas que não estão aparecendo;
`DuplicateSceneItem` só com o uuid do destino põe a cópia na cena de origem, sem dizer nada.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import math
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

VIDEO, AUDIO = 1, 2
KINDS = {  # tipo → (versão atual, capacidades)
    "color_source": ("color_source_v3", VIDEO), "image_source": ("image_source", VIDEO),
    "text_gdiplus": ("text_gdiplus_v3", VIDEO), "browser_source": ("browser_source", VIDEO | AUDIO),
    "ffmpeg_source": ("ffmpeg_source", VIDEO | AUDIO), "dshow_input": ("dshow_input", VIDEO | AUDIO),
    "wasapi_input_capture": ("wasapi_input_capture", AUDIO), "wasapi_output_capture": ("wasapi_output_capture", AUDIO),
    "ndi_source": ("ndi_source", VIDEO | AUDIO), "monitor_capture": ("monitor_capture", VIDEO),
    "window_capture": ("window_capture", VIDEO | AUDIO),
    "wasapi_process_output_capture": ("wasapi_process_output_capture", AUDIO),
}
FILTERS = {  # tipo → ajustes que o OBS informa como padrão
    "color_filter_v2": {"brightness": 0.0, "contrast": 0.0, "gamma": 0.0, "hue_shift": 0.0, "opacity": 1.0, "saturation": 0.0},
    "chroma_key_filter_v2": {"key_color_type": "green", "similarity": 400, "smoothness": 80, "spill": 100},
    "crop_filter": {"relative": True}, "sharpness_filter_v2": {"sharpness": 0.08}, "gain_filter": {"db": 0.0},
    "noise_suppress_filter_v2": {"method": "rnnoise", "suppress_level": -30},
}
MEDIA = "OBS_MEDIA_STATE_"
OPEN_S = 0.06  # tempo que um vídeo leva para começar
DEVICES = {  # tipo → ajuste que diz qual é o aparelho
    "dshow_input": "video_device_id", "wasapi_input_capture": "device_id", "wasapi_output_capture": "device_id",
    "wasapi_process_output_capture": "window", "monitor_capture": "monitor_id", "window_capture": "window",
    "ndi_source": "ndi_source_name",
}
CONNECT_S = 0.05  # tempo que uma câmera leva para mandar a primeira imagem
FRAME_S = 0.1  # de um quadro da câmera ao outro
ASYNC_S = 0.02  # atraso de quem o OBS manda para a fila da interface
LIST_DELAY_S = 0.05  # tempo em que a lista de cenas ainda traz a que foi apagada: de 15 a 47 ms no OBS


class SimError(Exception):
    def __init__(self, code: int, comment: str = "") -> None:
        super().__init__(comment)
        self.code, self.comment = code, comment


class NoReply(Exception):
    """O OBS recebe o pedido e nunca responde."""


def _through_obs_data(value: Any) -> Any:
    """O que sobra de um JSON depois de passar pelo formato interno do OBS: nulos e listas de textos ou números somem."""
    if isinstance(value, dict):
        return {k: _through_obs_data(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_through_obs_data(v) for v in value if isinstance(v, dict)]
    return value


@dataclass
class SimItem:
    id: int
    source: str  # uuid da fonte ou da cena
    enabled: bool = True
    locked: bool = False
    transform: dict[str, Any] = field(default_factory=lambda: {
        "alignment": 5, "boundsAlignment": 0, "boundsHeight": 1.0, "boundsType": "OBS_BOUNDS_NONE", "boundsWidth": 1.0,
        "cropBottom": 0, "cropLeft": 0, "cropRight": 0, "cropToBounds": False, "cropTop": 0, "height": 1080.0,
        "positionX": 0.0, "positionY": 0.0, "rotation": 0.0, "scaleX": 1.0, "scaleY": 1.0, "sourceHeight": 1080.0,
        "sourceWidth": 1920.0, "width": 1920.0,
    })


@dataclass
class SimScene:
    name: str
    uuid: str = field(default_factory=lambda: str(uuid.uuid4()))
    items: list[SimItem] = field(default_factory=list)  # de baixo para cima
    override: tuple[str, int] | None = None
    next_id: int = 1
    is_group: bool = False
    filters: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class SimInput:
    name: str
    kind: str  # sem versão
    settings: dict[str, Any] = field(default_factory=dict)
    uuid: str = field(default_factory=lambda: str(uuid.uuid4()))
    muted: bool = False
    volume: float = 1.0
    media: str = "NONE"
    duration_ms: int | None = None
    started: float = 0.0
    generation: int = 0  # cada (re)início do vídeo invalida os avisos do anterior
    opened: str = ""  # arquivo que o OBS está usando: só muda no quadro seguinte ao pedido
    leftover: bool = False  # guarda um quadro antigo, que pisca quando a fonte entrar no ar
    removed: bool = False  # apagada por pedido: sai de cada cena só quando ela for desenhada
    filters: list[dict[str, Any]] = field(default_factory=list)
    refreshed: int = 0  # vezes em que apertaram o "Atualizar" da página
    since: float = 0.0  # quando o aparelho foi escolhido
    seen: bool = False  # NDI, tela e janela só recebem enquanto aparecem; os outros dois guardam a última imagem
    drawn: bool = False  # escondida, uma câmera só guarda o quadro que chegar no instante de uma foto


@dataclass(frozen=True)
class Frame:
    """O que está mesmo na tela: a cena e, no modo estúdio com duplicação, os itens dela congelados no corte."""

    scene: str
    items: tuple[str, ...] | None = None


class SimulatedObs:
    PER_COLLECTION = ("scenes", "inputs", "program", "preview", "transition", "duration_ms")

    def __init__(self, password: str = "") -> None:
        self.password = password
        self.scenes: dict[str, SimScene] = {}
        self.inputs: dict[str, SimInput] = {}
        self.transitions = {"Cortar": "cut_transition", "Esmaecer": "fade_transition"}
        self.transition, self.duration_ms = "Cortar", 300
        self.program = self.preview = ""
        self.frame: Frame | None = None
        self.previous: Frame | None = None  # a cena que ainda está saindo, durante a transição
        self.running: asyncio.Task | None = None
        self._running_override = self._running_fade = False
        self._interrupted = False
        self.frozen = False
        self.studio, self.duplicate = False, True
        self.streaming = self.reconnecting = self.recording = False
        self.skipped_frames = 0
        self.global_audio: dict[str, str] = {}
        self.levels: dict[str, float | None] = {}  # nome da fonte → pico. None = não manda som, como webcam sem microfone
        self.videos: dict[str, float | None] = {}  # arquivo → segundos (None: com defeito)
        self.vendor_events: list[dict[str, Any]] = []
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.sound_log: list[frozenset[str]] = []  # fontes que soaram sem falhar em cada trecho
        self.picture_log: list[str] = []  # cenas que passaram pela tela
        self.flashes: list[str] = []  # fontes que entraram mostrando um quadro antigo
        self.devices: dict[str, list[tuple[str, str]]] = {}  # tipo → (nome, valor) do que o PC enxerga
        self.missing_kinds: set[str] = set()  # tipos de um plugin que não está instalado
        self.online: set[str] = set()  # endereços de câmera IP que respondem
        self._ndi_found: list[tuple[str, str]] = []
        self.not_ready = False
        self.fail: dict[str, int] = {}  # pedido → código de erro a devolver
        self.collection = "Rádio"
        self._closed: dict[str, dict[str, Any]] = {}  # as outras coleções de cenas, como estavam quando foram fechadas
        self._once: dict[str, list[Callable[[], None]]] = {}
        self._unlist: Callable[[], None] | None = None  # tira da lista a cena apagada
        self._clients: dict[ServerConnection, int] = {}
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------ montagem
    def add_scene(self, name: str) -> SimScene:
        scene = SimScene(name)
        self.scenes[scene.uuid] = scene
        if not self.program:
            self.program = scene.uuid
            self.frame = Frame(scene.uuid)
            self.picture_log.append(name)
        return scene

    def add_group(self, name: str, scene: SimScene) -> SimScene:
        group = SimScene(name, is_group=True)
        self.scenes[group.uuid] = group
        self.add_item(scene, group.uuid)
        return group

    def add_input(self, name: str, kind: str, scene: SimScene | None = None, *, enabled: bool = True,
                  **settings: Any) -> SimInput:
        source = SimInput(name, kind, settings, opened=settings.get("local_file") or settings.get("input", ""))
        self.inputs[source.uuid] = source
        if scene is not None:
            self.add_item(scene, source.uuid, enabled)
        return source

    def add_item(self, scene: SimScene, source: str, enabled: bool = True) -> SimItem:
        item = SimItem(scene.next_id, source, enabled)
        if source in self.inputs and not KINDS[self.inputs[source].kind][1] & VIDEO:
            item.transform.update(sourceWidth=0.0, sourceHeight=0.0, width=0.0, height=0.0)
        scene.next_id += 1
        scene.items.append(item)
        return item

    def scene(self, name: str) -> SimScene:
        return next(s for s in self.scenes.values() if s.name == name)

    def input(self, name: str) -> SimInput:
        return next(i for i in self.inputs.values() if i.name == name)

    # ----------------------------------------------------------- o que aparece
    def _sources(self, uuid_: str, seen: tuple[str, ...] = ()) -> list[str]:
        """Fontes ligadas na cena agora, uma entrada por aparição."""
        found = []
        for item in self.scenes[uuid_].items:
            if item.enabled:
                found += self._expand(item.source, (*seen, uuid_))
        return found

    def _expand(self, source: str, seen: tuple[str, ...]) -> list[str]:
        if source in self.scenes:
            return [] if source in seen else self._sources(source, seen)
        return [source] if source in self.inputs else []

    def frame_sources(self, frame: Frame | None) -> list[str]:
        if frame is None:
            return []
        if frame.items is None:
            return self._sources(frame.scene) if frame.scene in self.scenes else []
        return [s for source in frame.items for s in self._expand(source, (frame.scene,))]

    @property
    def on_screen(self) -> str:
        """Nome da cena que está mesmo na tela."""
        return self.scenes[self.frame.scene].name if self.frame and self.frame.scene in self.scenes else ""

    def shown_names(self) -> list[str]:
        """Fontes que estão mesmo na tela, por nome."""
        return [self.inputs[s].name for s in self.frame_sources(self.frame)]

    def sounding(self, frame: Frame | None) -> list[str]:
        """Fontes que soam nesse quadro (repetidas se aparecem mais de uma vez: soam dobradas)."""
        return [self.inputs[s].name for s in self.frame_sources(frame)
                if KINDS[self.inputs[s].kind][1] & AUDIO and not self.inputs[s].muted
                and self.levels.get(self.inputs[s].name, 0.1) is not None
                and (self.inputs[s].kind != "browser_source" or self.inputs[s].settings.get("reroute_audio"))]

    def _log_sound(self) -> None:
        now = set(self.sounding(self.frame))
        self.sound_log.append(frozenset(now & set(self.sounding(self.previous)) if self.previous else now))

    # ------------------------------------------------------------- transições
    def _new_frame(self, scene: str) -> Frame:
        if self.studio and self.duplicate:
            return Frame(scene, tuple(i.source for i in self.scenes[scene].items if i.enabled))
        return Frame(scene)

    def _show(self, frame: Frame, leaving: Frame | None) -> None:
        before = set(self.frame_sources(self.frame)) | set(self.frame_sources(self.previous))
        if frame.scene != (self.frame.scene if self.frame else ""):
            self.picture_log.append(self.scenes[frame.scene].name)
        self.frame, self.previous = frame, leaving
        self._prune()
        self._log_sound()
        after = set(self.frame_sources(frame)) | set(self.frame_sources(leaving))
        for source in after - before:
            self._activated(self.inputs[source])
        for source in before - after:
            if source in self.inputs:
                self._deactivated(self.inputs[source])

    def cut(self, target: str) -> None:
        """O que acontece no OBS quando alguém pede uma cena no ar, pela tela dele ou pelo WebSocket."""
        same = target == self.program
        leaving_scene, self.program = self.program, target
        if self.running is not None:
            if self.studio and self._running_fade:  # vai dizer que trocou, mas a imagem não vai
                return
            self.running.cancel()
            self.emit("SceneTransitionEnded", **self._transition_event())
            self._interrupted = True
            if self._running_override:
                self.frozen, self.running, self.previous = True, None, None
                return
        elif self.frozen and same:
            return
        elif same and not (self.studio and self.duplicate):
            return
        self.frozen = False
        override = self.scenes[target].override
        name, duration = override or (self.transition, self.duration_ms)
        self._running_fade = self.transitions[name] == "fade_transition"
        seconds = duration / 1000 if self._running_fade else ASYNC_S
        self._running_override = override is not None
        leaving = self.frame
        self._show(self._new_frame(target), leaving)
        self.emit("SceneTransitionStarted", **self._transition_event(name))
        self.running = asyncio.create_task(self._finish(seconds, name, leaving_scene))

    def open_collection(self, name: str) -> None:
        """Alguém abre outra coleção de cenas (nova, se não existir). O OBS guarda a atual com a cena que está no ar."""
        self._settle_list()
        self.emit("CurrentSceneCollectionChanging", sceneCollectionName=self.collection)
        if self.running is not None:  # a transição some sem aviso de fim
            self.running.cancel()
        self._closed[self.collection] = {key: getattr(self, key) for key in self.PER_COLLECTION}
        for source in set(self.frame_sources(self.frame)):
            self._deactivated(self.inputs[source])
        self.running = self.frame = self.previous = None
        self.frozen = self._interrupted = False
        self.collection, scene = name, SimScene("Cena")
        new = dict(zip(self.PER_COLLECTION, ({scene.uuid: scene}, {}, scene.uuid, "", "Esmaecer", 300), strict=True))
        vars(self).update(self._closed.pop(name, new))
        self.preview = self.preview or self.program
        self._show(self._new_frame(self.program), None)
        self.emit("CurrentSceneCollectionChanged", sceneCollectionName=name)

    async def _finish(self, seconds: float, name: str, leaving_scene: str) -> None:
        await asyncio.sleep(seconds)
        self.running = None
        self._show(self.frame, None)
        self.emit("SceneTransitionVideoEnded", **self._transition_event(name))
        self.later(ASYNC_S, lambda: self._set_preview(leaving_scene))  # só um pouco depois do aviso de fim
        if not self._interrupted and self.program:
            self.emit("CurrentProgramSceneChanged", **self._scene_event(self.program))
        self._interrupted = False
        self.emit("SceneTransitionEnded", **self._transition_event(name))

    def _set_preview(self, scene: str) -> None:
        if self.studio and scene in self.scenes:
            self.preview = scene
            self._prune()
            self.emit("CurrentPreviewSceneChanged", **self._scene_event(scene))

    def _transition_event(self, name: str | None = None) -> dict[str, Any]:
        return {"transitionName": name or self.transition, "transitionUuid": "t"}

    # ------------------------------------------------------------------ vídeo
    def _activated(self, source: SimInput) -> None:
        if source.kind == "ffmpeg_source":
            if source.leftover:
                self.flashes.append(source.name)
            if source.settings.get("restart_on_activate", True):
                self._play(source)

    def _deactivated(self, source: SimInput) -> None:
        if source.kind == "ffmpeg_source" and source.settings.get("close_when_inactive"):
            source.generation += 1
            source.media, source.duration_ms = "ENDED" if source.media != "NONE" else "NONE", None
            source.leftover = not source.settings.get("clear_on_media_end", True)

    def _play(self, source: SimInput) -> None:
        source.generation += 1
        self.later(0, self._playing(source, source.generation))

    def _apply_file(self, source: SimInput) -> None:
        """As configurações valem no quadro seguinte: duas mudanças seguidas viram uma, e o mesmo arquivo não reabre."""
        path = source.settings.get("local_file") or source.settings.get("input", "")
        if path == source.opened:
            return
        source.opened = path
        source.generation += 1
        if source.media == "PLAYING":
            source.duration_ms = 0
        active = source.uuid in self.frame_sources(self.frame)
        if active or not source.settings.get("restart_on_activate", True):
            self._play(source)

    async def _playing(self, source: SimInput, generation: int) -> None:
        seconds = self.videos.get(source.opened)
        event = {"inputName": source.name, "inputUuid": source.uuid}
        await asyncio.sleep(OPEN_S / 2)
        if source.generation != generation:
            return
        self.emit("MediaInputPlaybackStarted", **event)  # o OBS avisa que começou até quando o arquivo não presta
        if seconds is None:
            source.media, source.duration_ms = "ENDED", None
            self.emit("MediaInputPlaybackEnded", **event)
            return
        source.media, source.duration_ms, source.started = "PLAYING", -9223372036854775, time.monotonic()
        source.leftover = source.uuid not in self.frame_sources(self.frame)
        await asyncio.sleep(OPEN_S / 2)
        if source.generation == generation:
            source.duration_ms = int(seconds * 1000)
        while source.generation == generation:
            await asyncio.sleep(seconds)
            if source.generation != generation:
                return
            if not source.settings.get("looping"):
                source.media, source.duration_ms = "ENDED", None
                self.emit("MediaInputPlaybackEnded", **event)
                return
            source.started = time.monotonic()

    # ------------------------------------------------------------ transmissão
    def set_stream(self, state: str) -> None:
        """STARTED, STOPPED, RECONNECTING ou RECONNECTED, como o OBS avisa."""
        self.streaming, self.reconnecting = state != "STOPPED", state == "RECONNECTING"
        self.emit("StreamStateChanged", outputActive=self.streaming, outputState=f"OBS_WEBSOCKET_OUTPUT_{state}")

    # --------------------------------------------------------------- servidor
    async def drop_clients(self) -> None:
        """Derruba as conexões, como se a rede ou o OBS tivessem caído."""
        for socket in list(self._clients):
            await socket.close()

    def later(self, delay: float, work: Any) -> None:
        async def run() -> None:
            await asyncio.sleep(delay)
            result = work() if callable(work) else work
            if asyncio.iscoroutine(result):
                await result

        task = asyncio.ensure_future(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def once(self, event: str, action: Callable[[], None]) -> None:
        """Faz algo logo depois do próximo aviso com esse nome (por exemplo, cortar no meio de uma transição)."""
        self._once.setdefault(event, []).append(action)

    def emit(self, name: str, **data: Any) -> None:
        for action in self._once.pop(name, []):
            self.later(0, action)
        for socket, events in list(self._clients.items()):
            if name != "InputVolumeMeters" or events & (1 << 16):
                self.later(0, self._send(socket, 5, {"eventType": name, "eventIntent": 1, "eventData": data}))

    @staticmethod
    async def _send(socket: ServerConnection, op: int, data: dict[str, Any]) -> None:
        try:
            await socket.send(json.dumps({"op": op, "d": data}))
        except ConnectionClosed:
            pass

    async def handle(self, socket: ServerConnection) -> None:
        hello: dict[str, Any] = {"obsWebSocketVersion": "5.7.4", "rpcVersion": 1}
        salt, challenge = secrets.token_hex(8), secrets.token_hex(8)
        if self.password:
            hello["authentication"] = {"challenge": challenge, "salt": salt}
        await self._send(socket, 0, hello)
        try:
            identify = json.loads(await socket.recv())["d"]
            if self.password:
                digest = lambda text: base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()  # noqa: E731
                if identify.get("authentication") != digest(digest(self.password + salt) + challenge):
                    await socket.close(4009, "Authentication failed.")
                    return
            await self._send(socket, 2, {"negotiatedRpcVersion": 1})
            self._clients[socket] = identify.get("eventSubscriptions", 2047)
            async for raw in socket:
                message = json.loads(raw)
                op, data = message["op"], message["d"]
                if op == 3:
                    self._clients[socket] = data.get("eventSubscriptions", 2047)
                    await self._send(socket, 2, {"negotiatedRpcVersion": 1})
                try:
                    if op == 6:
                        await self._send(socket, 7, {"requestId": data["requestId"], **self.answer(data)})
                    elif op == 8:
                        results = [self.answer(item) for item in data["requests"]]
                        await self._send(socket, 9, {"requestId": data["requestId"], "results": results})
                except NoReply:
                    pass
        except ConnectionClosed:
            pass
        finally:
            self._clients.pop(socket, None)

    def answer(self, request: dict[str, Any]) -> dict[str, Any]:
        name, data = request["requestType"], request.get("requestData") or {}
        self.requests.append((name, data))
        status: dict[str, Any] = {"result": True, "code": 100}
        reply: dict[str, Any] = {}
        try:
            handler: Callable[[dict[str, Any]], dict | None] | None = getattr(self, f"r_{name}", None)
            if self.not_ready:
                raise SimError(207, "OBS is not ready to perform the request.")
            if name in self.fail:
                raise SimError(self.fail[name], "simulado")
            if handler is None:
                raise SimError(204, "Your request type is not valid.")
            reply = handler(data) or {}
        except SimError as exc:
            status = {"result": False, "code": exc.code, "comment": exc.comment}
        except KeyError as exc:
            status = {"result": False, "code": 300, "comment": f"Your request is missing the {exc} field."}
        return {"requestType": name, "requestStatus": status, "responseData": reply}

    async def meters(self) -> None:
        while True:
            await asyncio.sleep(0.05)
            if any(events & (1 << 16) for events in self._clients.values()):
                active = [self.inputs[s] for s in dict.fromkeys(self.frame_sources(self.frame))
                          if KINDS[self.inputs[s].kind][1] & AUDIO]
                active += [i for i in self.inputs.values() if i.name in self.global_audio.values()]
                self.emit("InputVolumeMeters", inputs=[
                    {"inputName": i.name, "inputUuid": i.uuid, "inputLevelsMul": [] if level is None else
                     [[(0.0 if i.muted else level) / 2, 0.0 if i.muted else level, level]] * 2}
                    for i in active for level in (self.levels.get(i.name, 0.1),)])

    # ------------------------------------------------------------- buscas
    def _scene_event(self, uuid_: str) -> dict[str, str]:
        return {"sceneName": self.scenes[uuid_].name, "sceneUuid": uuid_}

    def _pick(self, options: dict[str, Any], data: dict[str, Any], kind: str) -> Any:
        if f"{kind}Uuid" in data:
            found = options.get(data[f"{kind}Uuid"])
        elif f"{kind}Name" in data:
            found = next((o for o in options.values() if o.name == data[f"{kind}Name"]), None)
        else:
            raise SimError(300, f"Your request must contain at least one of: `{kind}Name`, `{kind}Uuid`.")
        if found is None:
            raise SimError(600, f"No source was found by the {'UUID' if f'{kind}Uuid' in data else 'name'}.")
        return found

    def _scene(self, data: dict[str, Any]) -> SimScene:
        return self._pick(self.scenes, data, "scene")

    def _input(self, data: dict[str, Any]) -> SimInput:
        return self._pick(self.inputs, data, "input")

    def _source(self, data: dict[str, Any]) -> SimScene | SimInput:
        return self._pick({**self.scenes, **self.inputs}, data, "source")

    def _audio(self, data: dict[str, Any]) -> SimInput:
        source = self._input(data)
        if not KINDS[source.kind][1] & AUDIO:
            raise SimError(604, "The specified input does not support audio.")
        return source

    def _item(self, data: dict[str, Any]) -> tuple[SimScene, SimItem]:
        scene = self._scene(data)
        item = next((i for i in scene.items if i.id == data["sceneItemId"]), None)
        if item is None:
            raise SimError(600, "No scene items were found in the specified scene by that ID.")
        return scene, item

    # -------------------------------------------------------------- pedidos
    def r_GetVersion(self, _d: dict) -> dict:
        requests = [name[2:] for name in dir(self) if name.startswith("r_")]
        return {"obsVersion": "32.2.2", "obsWebSocketVersion": "5.7.4", "rpcVersion": 1, "availableRequests": requests,
                "supportedImageFormats": ["jpg", "png"], "platform": "windows", "platformDescription": "Simulador"}

    def r_GetStats(self, _d: dict) -> dict:
        return {"cpuUsage": 4.2, "memoryUsage": 512.0, "availableDiskSpace": 200000.0, "activeFps": 30.0,
                "averageFrameRenderTime": 1.2, "renderSkippedFrames": 0, "renderTotalFrames": 1000,
                "outputSkippedFrames": 0, "outputTotalFrames": 0}

    def r_GetVideoSettings(self, _d: dict) -> dict:
        return {"baseWidth": 1920, "baseHeight": 1080, "outputWidth": 1920, "outputHeight": 1080,
                "fpsNumerator": 30, "fpsDenominator": 1}

    def r_GetSceneCollectionList(self, _d: dict) -> dict:
        return {"currentSceneCollectionName": self.collection, "sceneCollections": [self.collection, *self._closed]}

    def r_GetSceneList(self, _d: dict) -> dict:
        def current(kind: str, uuid_: str | None) -> dict:
            scene = self.scenes.get(uuid_ or "")
            return {f"current{kind}SceneName": scene.name if scene else None,
                    f"current{kind}SceneUuid": scene.uuid if scene else None}

        scenes = [s for s in self.scenes.values() if not s.is_group]
        listed = [{"sceneIndex": n, "sceneName": s.name, "sceneUuid": s.uuid} for n, s in enumerate(reversed(scenes))]
        return {**current("Program", self.program), **current("Preview", self.preview if self.studio else None),
                "scenes": listed}

    def r_CreateScene(self, d: dict) -> dict:
        if any(s.name == d["sceneName"] for s in (*self.scenes.values(), *self.inputs.values())):
            raise SimError(601, "A source already exists by that scene name.")
        return {"sceneUuid": self.add_scene(d["sceneName"]).uuid}

    def _rename(self, thing: SimScene | SimInput, name: str) -> None:
        if any(other.name == name and other is not thing for other in (*self.scenes.values(), *self.inputs.values())):
            raise SimError(601, "A source already exists by that new name.")
        thing.name = name

    def r_SetSceneName(self, d: dict) -> None:
        self._rename(self._scene(d), d["newSceneName"])

    def r_SetInputName(self, d: dict) -> None:
        self._rename(self._input(d), d["newInputName"])

    def r_RemoveScene(self, d: dict) -> None:
        if len(self.scenes) == 1:
            raise SimError(603, "You cannot remove the last scene in the collection.")
        self.remove_scene(self._scene(d))

    def remove_scene(self, scene: SimScene, *, in_window: bool = False) -> None:
        """A vizinha entra no lugar dela, e só depois a lista se acerta. Por pedido, o aviso de que a cena foi apagada é o
        primeiro a sair; quando uma pessoa a apaga na janela do OBS (`in_window`), é o último."""
        def removed() -> None:
            self.emit("SceneRemoved", sceneName=scene.name, sceneUuid=scene.uuid, isGroup=False)

        def unlist() -> None:
            del self.scenes[scene.uuid]
            for other in self.scenes.values():
                other.items = [i for i in other.items if i.source != scene.uuid]
            if self.program == scene.uuid:  # modo estúdio: a cópia dela continua na tela, sem cena nenhuma no ar
                self.program = ""
            self.emit("SceneListChanged", scenes=[])
            if in_window:
                removed()

        self._settle_list()
        if not in_window:
            removed()
        listed = [uuid_ for uuid_, s in self.scenes.items() if not s.is_group]
        at = listed.index(scene.uuid)
        neighbour = (listed[at + 1:] or listed[at - 1:])[0]  # a lista do OBS passa para a de baixo
        if self.preview == scene.uuid:
            self._set_preview(neighbour)
        replaced = self.program == scene.uuid and not self.studio
        if replaced:
            if self.running is not None:  # no meio do esmaecer de entrada: ele acaba ali mesmo
                self.running.cancel()
                self.running = None
                self.emit("SceneTransitionEnded", **self._transition_event())
            self.program = neighbour
            self._show(self._new_frame(neighbour), None)
            self.emit("CurrentProgramSceneChanged", **self._scene_event(neighbour))
        self._unlist = unlist
        if replaced or in_window:
            self.later(LIST_DELAY_S, self._settle_list)
        else:
            self._settle_list()

    def _settle_list(self) -> None:
        if self._unlist is not None:
            unlist, self._unlist = self._unlist, None
            unlist()

    def r_GetCurrentProgramScene(self, _d: dict) -> dict:
        if self.program not in self.scenes:
            raise NoReply
        event = self._scene_event(self.program)
        return {**event, **{f"currentProgramS{key[1:]}": value for key, value in event.items()}}

    def r_SetCurrentProgramScene(self, d: dict) -> None:
        self.cut(self._scene(d).uuid)

    def r_SetCurrentPreviewScene(self, d: dict) -> None:
        if not self.studio:
            raise SimError(506, "Studio mode is not active.")
        self.later(ASYNC_S, lambda uuid_=self._scene(d).uuid: self._set_preview(uuid_))

    def r_GetStudioModeEnabled(self, _d: dict) -> dict:
        return {"studioModeEnabled": self.studio}

    def r_SetStudioModeEnabled(self, d: dict) -> None:
        self.studio = d["studioModeEnabled"]
        self.preview = self.program if self.studio else ""

    def r_GetSceneSceneTransitionOverride(self, d: dict) -> dict:
        name, duration = self._scene(d).override or (None, None)
        return {"transitionName": name, "transitionDuration": duration}

    def r_SetSceneSceneTransitionOverride(self, d: dict) -> None:
        name = d.get("transitionName")
        if name is not None and name not in self.transitions:
            raise SimError(600, "No scene transition was found by that name.")
        self._scene(d).override = (name, d.get("transitionDuration") or 300) if name else None

    def _transition(self) -> dict[str, Any]:
        kind = self.transitions[self.transition]
        fixed = kind == "cut_transition"
        return {"transitionName": self.transition, "transitionUuid": "t", "transitionKind": kind, "transitionFixed": fixed,
                "transitionDuration": None if fixed else self.duration_ms, "transitionConfigurable": False,
                "transitionSettings": None}

    def r_GetCurrentSceneTransition(self, _d: dict) -> dict:
        return self._transition()

    def r_GetSceneTransitionList(self, _d: dict) -> dict:
        return {"currentSceneTransitionName": self.transition, "currentSceneTransitionUuid": "t",
                "currentSceneTransitionKind": self.transitions[self.transition],
                "transitions": [{"transitionName": n, "transitionUuid": n, "transitionKind": k, "transitionFixed": False,
                                 "transitionConfigurable": False} for n, k in self.transitions.items()]}

    def r_SetCurrentSceneTransition(self, d: dict) -> None:
        name = d["transitionName"]
        if name not in self.transitions:
            raise SimError(600, "No scene transition was found by that name.")

        def apply() -> None:
            if self.running is None:  # durante uma transição o OBS ignora, calado
                self.transition = name

        self.later(ASYNC_S, apply)

    def r_SetCurrentSceneTransitionDuration(self, d: dict) -> None:
        if not 50 <= d["transitionDuration"] <= 20000:
            raise SimError(402, "The field value of `transitionDuration` is below the minimum of `50.000000`")
        self.duration_ms = d["transitionDuration"]

    def r_GetInputList(self, _d: dict) -> dict:
        return {"inputs": [{"inputName": i.name, "inputUuid": i.uuid, "inputKind": KINDS[i.kind][0],
                            "unversionedInputKind": i.kind, "inputKindCaps": KINDS[i.kind][1]}
                           for i in self.inputs.values()]}

    def r_GetSpecialInputs(self, _d: dict) -> dict:
        return {k: self.global_audio.get(k) for k in ("desktop1", "desktop2", "mic1", "mic2", "mic3", "mic4")}

    def r_CreateInput(self, d: dict) -> dict:
        scene, name = self._scene(d), d["inputName"]
        if any(s.name == name for s in (*self.scenes.values(), *self.inputs.values())):
            raise SimError(601, "A source already exists by that input name.")
        kind = next((k for k, (versioned, _caps) in KINDS.items() if d["inputKind"] in (k, versioned)), None)
        if kind is None or kind in self.missing_kinds:
            raise SimError(605, "Your specified input kind is not supported by OBS.")
        source = self.add_input(name, kind, **(d.get("inputSettings") or {}))
        source.since = time.monotonic()
        return {"inputUuid": source.uuid, "sceneItemId": self.add_item(scene, source.uuid, d.get("sceneItemEnabled", True)).id}

    def r_RemoveInput(self, d: dict) -> None:
        source = self._input(d)
        source.removed = True
        self.emit("InputRemoved", inputName=source.name, inputUuid=source.uuid)
        self._prune()

    def _prune(self) -> None:
        """Tira as fontes apagadas das cenas que estão aparecendo, e esquece as que não sobraram em nenhuma. Nas outras elas
        continuam, com o nome ocupado e respondendo aos pedidos."""
        gone = {uuid_ for uuid_, source in self.inputs.items() if source.removed}
        if not gone:
            return
        drawn = [f.scene for f in (self.frame, self.previous) if f] + ([self.preview] if self.studio else [])
        while drawn:
            if scene := self.scenes.get(drawn.pop()):
                scene.items = [i for i in scene.items if i.source not in gone]
                drawn += [i.source for i in scene.items if i.source in self.scenes]
        self._forget(gone)

    def _forget(self, sources: set[str]) -> None:
        held = {item.source for scene in self.scenes.values() for item in scene.items}
        for uuid_ in sources - held:
            self.inputs.pop(uuid_, None)

    def r_GetInputSettings(self, d: dict) -> dict:
        source = self._input(d)
        return {"inputKind": KINDS[source.kind][0], "inputSettings": dict(source.settings)}

    def r_SetInputSettings(self, d: dict) -> None:
        source, changed = self._input(d), d["inputSettings"]
        source.settings = {**source.settings, **changed} if d.get("overlay", True) else dict(changed)
        source.since = time.monotonic()
        if source.kind == "ffmpeg_source":
            self.later(ASYNC_S, lambda: self._apply_file(source))

    def r_GetInputKindList(self, d: dict) -> dict:
        return {"inputKinds": [kind if d.get("unversioned") else versioned for kind, (versioned, _caps) in KINDS.items()
                               if kind not in self.missing_kinds]}

    def r_GetInputPropertiesListPropertyItems(self, d: dict) -> dict:
        source = self._input(d)
        if DEVICES.get(source.kind) != d["propertyName"]:
            raise SimError(600, "Unable to find a property by that name.")
        found = self.devices.get(source.kind, [])
        if source.kind == "ndi_source":  # responde com o que já sabia e só então procura na rede
            found, self._ndi_found = self._ndi_found, found
        items = [{"itemName": name, "itemValue": value, "itemEnabled": True} for name, value in found]
        if source.kind in ("monitor_capture", "window_capture"):
            items.insert(0, {"itemName": "[Selecione]", "itemValue": "DUMMY", "itemEnabled": False})
        return {"propertyItems": items}

    def r_PressInputPropertiesButton(self, d: dict) -> None:
        source = self._input(d)
        if source.kind != "browser_source" or d["propertyName"] != "refreshnocache":
            raise SimError(600, "Unable to find a property by that name.")
        source.refreshed += 1

    # --------------------------------------------------------------- filtros
    def _filter(self, d: dict) -> tuple[SimScene | SimInput, dict[str, Any]]:
        source = self._source(d)
        found = next((f for f in source.filters if f["filterName"] == d["filterName"]), None)
        if found is None:
            raise SimError(600, f"No filter was found in the source `{source.name}` with the name `{d['filterName']}`.")
        return source, found

    def r_GetSourceFilterList(self, d: dict) -> dict:
        return {"filters": [{**f, "filterIndex": n} for n, f in enumerate(self._source(d).filters)]}

    def r_GetSourceFilterDefaultSettings(self, d: dict) -> dict:
        if d["filterKind"] not in FILTERS:
            raise SimError(607)
        return {"defaultFilterSettings": FILTERS[d["filterKind"]]}

    def r_CreateSourceFilter(self, d: dict) -> None:
        source = self._source(d)
        if any(f["filterName"] == d["filterName"] for f in source.filters):
            raise SimError(601, "A filter already exists by that name.")
        source.filters.append({"filterName": d["filterName"], "filterKind": d["filterKind"], "filterEnabled": True,
                               "filterSettings": dict(d.get("filterSettings") or {})})

    def r_SetSourceFilterSettings(self, d: dict) -> None:
        found = self._filter(d)[1]
        found["filterSettings"] = {**(found["filterSettings"] if d.get("overlay", True) else {}), **d["filterSettings"]}

    def r_SetSourceFilterEnabled(self, d: dict) -> None:
        self._filter(d)[1]["filterEnabled"] = d["filterEnabled"]

    def r_RemoveSourceFilter(self, d: dict) -> None:
        source, found = self._filter(d)
        source.filters.remove(found)

    def r_GetInputMute(self, d: dict) -> dict:
        return {"inputMuted": self._audio(d).muted}

    def r_SetInputMute(self, d: dict) -> None:
        self._audio(d).muted = d["inputMuted"]
        self._log_sound()

    def r_GetInputVolume(self, d: dict) -> dict:
        volume = self._audio(d).volume
        return {"inputVolumeMul": volume, "inputVolumeDb": 20 * math.log10(volume) if volume else -100.0}

    def r_SetInputVolume(self, d: dict) -> None:
        source = self._audio(d)
        source.volume = d["inputVolumeMul"] if "inputVolumeMul" in d else 10 ** (d["inputVolumeDb"] / 20)

    def r_GetSourceActive(self, d: dict) -> dict:
        source = self._source(d).uuid
        active = source in self.frame_sources(self.frame) or source in self.frame_sources(self.previous)
        showing = self.studio and self.preview in self.scenes and source in self._sources(self.preview)
        return {"videoActive": active, "videoShowing": active or showing}

    def r_GetSourceScreenshot(self, d: dict) -> dict:
        from PIL import Image, ImageDraw, ImageFont

        source, now = self._source(d), time.monotonic()
        cameras = [one for one in map(self.inputs.get, self._expand(source.uuid, ()))
                   if one.kind in ("dshow_input", "ffmpeg_source")]
        for one in cameras:
            showing = self.r_GetSourceActive({"sourceUuid": one.uuid})["videoShowing"]
            one.drawn = one.drawn or showing or now % FRAME_S < FRAME_S / 3
        color = f"#{hashlib.sha256(source.name.encode()).hexdigest()[:6]}" if all(one.drawn for one in cameras) else "black"
        image = Image.new("RGB", (640, 360), color)
        ImageDraw.Draw(image).text((320, 180), source.name, fill="white", anchor="mm", font=ImageFont.load_default(36))
        buffer = io.BytesIO()
        image.save(buffer, "JPEG")
        return {"imageData": "data:image/jpg;base64," + base64.b64encode(buffer.getvalue()).decode()}

    def _has_picture(self, source: SimInput) -> bool:
        """A imagem já chegou? Até lá, o tamanho da fonte é zero."""
        if source.kind in ("ndi_source", "window_capture", "monitor_capture"):
            showing = self.r_GetSourceActive({"sourceUuid": source.uuid})["videoShowing"]
            source.seen = showing or (source.seen and source.kind != "monitor_capture")
            return source.seen
        if source.kind == "ffmpeg_source" and not source.settings.get("is_local_file", True):
            answers = source.settings.get("input") in self.online
        elif source.kind == "dshow_input" and self.devices.get(source.kind):
            answers = source.settings.get("video_device_id") in [value for _name, value in self.devices[source.kind]]
        else:
            return True
        return answers and time.monotonic() - source.since >= CONNECT_S

    def _transform(self, item: SimItem) -> dict[str, Any]:
        if item.source in self.scenes or self._has_picture(self.inputs[item.source]):
            return dict(item.transform)
        return item.transform | {"sourceWidth": 0.0, "sourceHeight": 0.0, "width": 0.0, "height": 0.0}

    def r_GetSceneItemList(self, d: dict) -> dict:
        listed = []
        for index, item in enumerate(self._scene(d).items):
            source = self.inputs.get(item.source)
            listed.append({
                "sceneItemId": item.id, "sceneItemIndex": index, "sceneItemEnabled": item.enabled,
                "sceneItemLocked": item.locked, "sceneItemTransform": self._transform(item), "sourceUuid": item.source,
                "sceneItemBlendMode": "OBS_BLEND_NORMAL", "inputKind": KINDS[source.kind][0] if source else None,
                "sourceName": source.name if source else self.scenes[item.source].name,
                "isGroup": None if source else self.scenes[item.source].is_group,
                "sourceType": "OBS_SOURCE_TYPE_INPUT" if source else "OBS_SOURCE_TYPE_SCENE",
            })
        return {"sceneItems": listed}

    def r_GetGroupSceneItemList(self, d: dict) -> dict:
        if not self._scene(d).is_group:
            raise SimError(602, "The specified source is not a group. (Is scene)")
        return self.r_GetSceneItemList(d)

    def r_GetSceneItemSource(self, d: dict) -> dict:
        source = (self.inputs | self.scenes)[self._item(d)[1].source]
        return {"sourceName": source.name, "sourceUuid": source.uuid}

    def r_CreateSceneItem(self, d: dict) -> dict:
        scene, source = self._scene(d), self._source(d)
        return {"sceneItemId": self.add_item(scene, source.uuid, d.get("sceneItemEnabled", True)).id}

    def r_RemoveSceneItem(self, d: dict) -> None:
        scene, item = self._item(d)
        scene.items.remove(item)
        self._forget({item.source} & set(self.inputs))  # a que não está em mais nenhuma cena deixa de existir

    def r_SetSceneItemEnabled(self, d: dict) -> None:
        self._item(d)[1].enabled = d["sceneItemEnabled"]
        self._log_sound()

    def r_SetSceneItemLocked(self, d: dict) -> None:
        self._item(d)[1].locked = d["sceneItemLocked"]

    def r_SetSceneItemIndex(self, d: dict) -> None:
        scene, item = self._item(d)
        scene.items.remove(item)
        scene.items.insert(d["sceneItemIndex"], item)

    def r_GetSceneItemTransform(self, d: dict) -> dict:
        return {"sceneItemTransform": self._transform(self._item(d)[1])}

    def r_SetSceneItemTransform(self, d: dict) -> None:
        item, changes = self._item(d)[1], d["sceneItemTransform"]
        for side in ("boundsWidth", "boundsHeight"):
            if changes.get(side, 1) < 1:
                raise SimError(402, f"The field value of `{side}` is below the minimum of `1.000000`")
        item.transform.update(changes)

    def r_DuplicateSceneItem(self, d: dict) -> dict:
        scene, item = self._item(d)
        target = self._pick(self.scenes, {"sceneName": d["destinationSceneName"]}, "scene") if "destinationSceneName" in d else scene
        made = self.add_item(target, item.source, item.enabled)
        made.locked, made.transform = item.locked, dict(item.transform)
        return {"sceneItemId": made.id}

    def r_GetMediaInputStatus(self, d: dict) -> dict:
        source = self._input(d)
        playing = source.media == "PLAYING"
        cursor = int((time.monotonic() - source.started) * 1000) if playing else None
        return {"mediaState": MEDIA + source.media, "mediaDuration": source.duration_ms, "mediaCursor": cursor}

    def r_TriggerMediaInputAction(self, d: dict) -> None:
        source, action = self._input(d), d["mediaAction"].removeprefix("OBS_WEBSOCKET_MEDIA_INPUT_ACTION_")
        if action in ("RESTART", "PLAY"):
            self._play(source)
        elif action == "STOP":
            source.generation += 1
            source.media, source.duration_ms, source.leftover = "STOPPED", None, False
        elif action == "PAUSE":
            source.generation += 1
            source.media = "PAUSED"
        else:
            raise SimError(400, "Unknown media action.")

    def r_CallVendorRequest(self, d: dict) -> dict:
        if d["vendorName"] != "obs-browser" or d["requestType"] != "emit_event":
            raise SimError(600, "No vendor was found by that name.")
        self.vendor_events.append(_through_obs_data(d["requestData"]))
        return {"vendorName": "obs-browser", "requestType": "emit_event", "responseData": {}}

    def r_GetStreamStatus(self, _d: dict) -> dict:
        return {"outputActive": self.streaming, "outputReconnecting": self.reconnecting, "outputTimecode": "00:00:00.000",
                "outputDuration": 60000 if self.streaming else 0, "outputCongestion": 0.0, "outputBytes": 0,
                "outputSkippedFrames": self.skipped_frames, "outputTotalFrames": 1800 if self.streaming else 0}

    def r_StartStream(self, _d: dict) -> None:
        if self.streaming:
            raise SimError(500, "")
        self.set_stream("STARTED")

    def r_StopStream(self, _d: dict) -> None:
        if not self.streaming:
            raise SimError(501, "")
        self.set_stream("STOPPED")

    def r_GetRecordStatus(self, _d: dict) -> dict:
        return {"outputActive": self.recording, "outputPaused": False, "outputTimecode": "00:00:00.000",
                "outputDuration": 1000 if self.recording else 0, "outputBytes": 0}

    def r_StartRecord(self, _d: dict) -> None:
        if self.recording:
            raise SimError(500, "")
        self.recording = True

    def r_StopRecord(self, _d: dict) -> dict:
        if not self.recording:
            raise SimError(501, "")
        self.recording = False
        return {"outputPath": "C:/Gravacoes/teste.mkv"}


def demo(password: str = "") -> SimulatedObs:
    """OBS com duas câmeras e o som da rádio dentro das cenas, como numa instalação nova."""
    obs = SimulatedObs(password)
    sound = obs.add_input("Áudio da mesa", "wasapi_input_capture")
    for scene, webcam in (("CAM FRENTE", "Webcam da frente"), ("CAM LADO", "Webcam do lado")):
        camera = obs.add_scene(scene)
        obs.add_input(webcam, "dshow_input", camera)
        obs.levels[webcam] = None
        obs.add_item(camera, sound.uuid)
    return obs


class SimulatorThread:
    """O simulador rodando numa thread, para os testes e para o comando `simulador`."""

    def __init__(self, sim: SimulatedObs, port: int = 0) -> None:
        self.sim, self.port = sim, port
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True, name="obs-simulado")
        self._server: Any = None

    def start(self) -> SimulatorThread:
        self._thread.start()
        self.open()
        return self

    def run(self, work: Any) -> Any:
        """Executa uma função ou corrotina na thread do simulador e devolve o resultado."""
        async def wrapped() -> Any:
            result = work() if callable(work) else work
            return await result if asyncio.iscoroutine(result) else result

        return asyncio.run_coroutine_threadsafe(wrapped(), self._loop).result(10)

    def open(self) -> None:
        async def begin() -> None:
            self._server = await serve(self.sim.handle, "127.0.0.1", self.port, max_size=None, close_timeout=0.1,
                                       subprotocols=["obswebsocket.json"])
            self.port = self._server.sockets[0].getsockname()[1]
            self.sim.later(0, self.sim.meters())

        self.run(begin())

    def close(self) -> None:
        """Fecha o OBS: derruba as conexões e a porta. `open` abre de novo, com as mesmas cenas."""
        async def end() -> None:
            for task in asyncio.all_tasks() - {asyncio.current_task()}:
                if task in self.sim._tasks or task is self.sim.running:
                    task.cancel()
            self._server.close()
            await self._server.wait_closed()

        self.run(end())

    def stop(self) -> None:
        self.close()
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
        self._loop.close()
