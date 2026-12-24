"""Fotografia do OBS: o que está no ar, cenas, fontes, transmissão e saúde."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from app.obs.client import Reply

HAS_VIDEO, HAS_AUDIO = 1 << 0, 1 << 1  # bits de inputKindCaps

# Uma viagem só por leitura. A ordem daqui é a ordem em que `read_state` desempacota.
STATE_REQUESTS: list[tuple[str, dict[str, Any]]] = [
    ("GetSceneList", {}),
    ("GetInputList", {}),
    ("GetSpecialInputs", {}),
    ("GetStudioModeEnabled", {}),
    ("GetSceneTransitionList", {}),
    ("GetStreamStatus", {}),
    ("GetRecordStatus", {}),
    ("GetStats", {}),
    ("GetVideoSettings", {}),
    ("GetSceneCollectionList", {}),
]


@dataclass(frozen=True)
class Scene:
    uuid: str
    name: str


@dataclass(frozen=True)
class Source:
    """Fonte do OBS (o "input" do obs-websocket)."""

    uuid: str
    name: str
    kind: str
    has_video: bool = True
    has_audio: bool = False


@dataclass(frozen=True)
class Transition:
    name: str
    kind: str


@dataclass(frozen=True)
class StreamStatus:
    active: bool = False
    reconnecting: bool = False
    seconds: int = 0
    skipped_frames: int = 0
    total_frames: int = 0
    congestion: float = 0.0
    bytes: int = 0

    @property
    def lost_percent(self) -> float:
        return 100 * self.skipped_frames / self.total_frames if self.total_frames else 0.0


@dataclass(frozen=True)
class RecordStatus:
    active: bool = False
    paused: bool = False
    seconds: int = 0


@dataclass(frozen=True)
class Stats:
    fps: float = 0.0
    cpu: float = 0.0
    memory_mb: float = 0.0
    free_disk_mb: float = 0.0
    render_skipped: int = 0
    render_total: int = 0
    render_ms: float = 0.0


@dataclass
class ObsState:
    connected: bool = False
    error: str = ""
    loading: bool = False  # sem `connected`: o OBS responde, mas ainda está abrindo ou trocando de coleção de cenas
    program: Scene | None = None
    preview: Scene | None = None  # só existe no modo estúdio
    studio_mode: bool = False
    scenes: list[Scene] = field(default_factory=list)  # na ordem em que o OBS mostra
    sources: list[Source] = field(default_factory=list)
    global_audio: list[str] = field(default_factory=list)  # aparelhos de Configurações > Áudio: tocam em qualquer cena
    transition: str = ""
    transitions: list[Transition] = field(default_factory=list)
    stream: StreamStatus = StreamStatus()
    record: RecordStatus = RecordStatus()
    stats: Stats = Stats()
    canvas: tuple[int, int] = (1920, 1080)
    collection: str = ""
    read_at: float = field(default_factory=time.monotonic)

    def scene_by_uuid(self, uuid: str) -> Scene | None:
        return next((s for s in self.scenes if s.uuid == uuid), None) if uuid else None

    def scene_by_name(self, name: str) -> Scene | None:
        return next((s for s in self.scenes if s.name == name), None) if name else None

    def source_by_uuid(self, uuid: str) -> Source | None:
        return next((s for s in self.sources if s.uuid == uuid), None) if uuid else None

    def source_by_name(self, name: str) -> Source | None:
        return next((s for s in self.sources if s.name == name), None) if name else None

    def transition_of_kind(self, kind: str) -> str | None:
        return next((t.name for t in self.transitions if t.kind == kind), None)

    @property
    def signature(self) -> tuple:
        """O que, mudando, obriga a rever papéis: cenas, fontes e coleção."""
        return self.collection, tuple(self.scenes), tuple(self.sources)


def parse_scenes(data: dict[str, Any]) -> tuple[list[Scene], Scene | None, Scene | None]:
    items = sorted(data["scenes"], key=lambda s: s["sceneIndex"], reverse=True)  # o 0 é o último da lista do OBS
    scenes = [Scene(s["sceneUuid"], s["sceneName"]) for s in items]

    def current(kind: str) -> Scene | None:
        uuid = data.get(f"current{kind}SceneUuid")
        return Scene(uuid, data.get(f"current{kind}SceneName") or "") if uuid else None

    return scenes, current("Program"), current("Preview")


def parse_source(item: dict[str, Any]) -> Source:
    caps = item["inputKindCaps"]
    return Source(item["inputUuid"], item["inputName"], item["unversionedInputKind"],
                  bool(caps & HAS_VIDEO), bool(caps & HAS_AUDIO))


def read_state(replies: list[Reply]) -> ObsState:
    """Monta o estado com as respostas de STATE_REQUESTS."""
    (scene_list, inputs, special, studio, transitions, stream, record, stats, video, collections) = (
        r.get() for r in replies)
    scenes, program, preview = parse_scenes(scene_list)
    return ObsState(
        connected=True,
        program=program,
        preview=preview,
        studio_mode=studio["studioModeEnabled"],
        scenes=scenes,
        sources=[parse_source(i) for i in inputs["inputs"]],
        global_audio=[name for name in special.values() if name],
        transition=transitions.get("currentSceneTransitionName") or "",
        transitions=[Transition(t["transitionName"], t["transitionKind"]) for t in transitions["transitions"]],
        stream=StreamStatus(
            active=stream["outputActive"], reconnecting=stream["outputReconnecting"],
            seconds=int(stream["outputDuration"] / 1000), skipped_frames=stream["outputSkippedFrames"],
            total_frames=stream["outputTotalFrames"], congestion=stream["outputCongestion"],
            bytes=int(stream["outputBytes"]),
        ),
        record=RecordStatus(record["outputActive"], record["outputPaused"], int(record["outputDuration"] / 1000)),
        stats=Stats(
            fps=stats["activeFps"], cpu=stats["cpuUsage"], memory_mb=stats["memoryUsage"],
            free_disk_mb=stats["availableDiskSpace"], render_skipped=stats["renderSkippedFrames"],
            render_total=stats["renderTotalFrames"], render_ms=stats["averageFrameRenderTime"],
        ),
        canvas=(video["baseWidth"], video["baseHeight"]),
        collection=collections["currentSceneCollectionName"],
    )
