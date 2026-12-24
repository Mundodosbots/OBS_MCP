"""Vídeos numa fonte de mídia do OBS: conferir antes de ir ao ar e acompanhar enquanto toca."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from app.obs.client import ObsError
from app.obs.service import ObsService

STOP = "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_STOP"
_NORMAL = {"restart_on_activate": True, "close_when_inactive": True, "clear_on_media_end": True}
# O OBS aplica as configurações só no quadro seguinte: duas mudanças seguidas viram uma, e o mesmo arquivo não reabre.
_FRAME_S = 0.1
OPEN_TIMEOUT_S = 5.0


class BadVideo(ObsError):
    """O arquivo não toca."""


@dataclass(frozen=True)
class Playback:
    state: str  # PLAYING, PAUSED, STOPPED, ENDED, NONE...
    duration_s: float  # 0 = ainda não se sabe
    cursor_s: float

    @property
    def playing(self) -> bool:
        """Está tocando mesmo. Só o estado não basta: arquivo com defeito também passa por PLAYING, sem duração."""
        return self.state == "PLAYING" and self.duration_s > 0

    @property
    def left_s(self) -> float:
        return max(self.duration_s - self.cursor_s, 0.0)


async def playback(obs: ObsService, source_uuid: str) -> Playback:
    data = await obs.call("GetMediaInputStatus", inputUuid=source_uuid)
    # antes de abrir o arquivo a duração vem como um número negativo enorme
    return Playback(data["mediaState"].removeprefix("OBS_MEDIA_STATE_"), max(data["mediaDuration"] or 0, 0) / 1000,
                    max(data["mediaCursor"] or 0, 0) / 1000)


async def load(obs: ObsService, source_uuid: str, path: Path) -> float:
    """Põe o vídeo na fonte, que está fora do ar, e confere se ele toca. Devolve a duração em segundos."""
    if not path.is_file():
        raise BadVideo(f"O arquivo do vídeo sumiu do disco: {path.name}")

    async def settings(**values: object) -> None:
        await obs.call("SetInputSettings", inputUuid=source_uuid, inputSettings=values, overlay=True)

    await settings(local_file="", **_NORMAL)
    await asyncio.sleep(_FRAME_S)
    # com estas duas opções desligadas o OBS toca a fonte mesmo escondida
    await settings(local_file=str(path), restart_on_activate=False, close_when_inactive=False)
    loop = asyncio.get_running_loop()
    started, seen_playing, duration = loop.time(), False, 0.0
    while loop.time() - started < OPEN_TIMEOUT_S:
        now = await playback(obs, source_uuid)
        if now.playing:
            duration = now.duration_s
            break
        seen_playing = seen_playing or now.state == "PLAYING"
        if now.state in ("ENDED", "ERROR") and (seen_playing or loop.time() - started > 1):
            break
        await asyncio.sleep(0.02)
    # parar antes de fechar apaga o último quadro; sem isso ele pisca quando a cena entra
    await obs.call("TriggerMediaInputAction", inputUuid=source_uuid, mediaAction=STOP)
    await asyncio.sleep(_FRAME_S)
    await settings(local_file="", **_NORMAL)
    await asyncio.sleep(_FRAME_S)
    if not duration:
        raise BadVideo(f"O OBS não conseguiu tocar o vídeo {path.name}: o arquivo está com defeito ou incompleto.")
    await settings(local_file=str(path))
    await asyncio.sleep(_FRAME_S)
    return duration
