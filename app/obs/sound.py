"""O som da rádio não pode parar.

No OBS, uma fonte de áudio que está dentro de uma cena fica muda quando outra cena vai ao ar. Só os aparelhos de
Configurações > Áudio tocam em todas. Então, antes de uma cena do sistema entrar, toda fonte com som da cena que está
no ar também é ligada nela, fora da tela. A fonte tem de aparecer uma vez só: repetida na mesma cena, soaria dobrada.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from app.obs.items import OFF_SCREEN_X, add_item, read_items, shown_sources, switch_items
from app.obs.service import ObsService
from app.obs.state import Source

SILENCE_DB = -60.0


async def audible(obs: ObsService, scene_uuid: str, *, off_screen: bool = True,
                  changes: dict[int, bool] | None = None) -> dict[str, Source]:
    """Fontes ligadas na cena que têm som, por uuid. As silenciadas entram: o operador pode reabrir a qualquer hora."""
    found: dict[str, Source] = {}
    for shown in await shown_sources(obs, scene_uuid, off_screen=off_screen, changes=changes):
        source = shown.source
        if not source.has_audio or source.uuid in found:
            continue
        if source.kind == "browser_source":  # página só tem som no OBS quando "Controlar áudio via OBS" está marcado
            settings = (await obs.call("GetInputSettings", inputUuid=source.uuid))["inputSettings"]
            if not settings.get("reroute_audio"):
                continue
        found[source.uuid] = source
    return found


async def missing(obs: ObsService, from_uuid: str, to_uuid: str) -> list[Source]:
    """Fontes que soam na primeira cena, que deve estar no ar, e se calariam na segunda. Não fazem falta as mudas nem a
    imagem que não manda som nenhum, como webcam sem microfone e câmera IP sem áudio."""
    needed, present = await audible(obs, from_uuid), await audible(obs, to_uuid)
    absent = [source for uuid, source in needed.items() if uuid not in present]
    if any(source.has_video for source in absent):
        sending = await obs.levels(0.3)
        absent = [source for source in absent if not source.has_video or source.uuid in sending]
    return [s for s in absent if not (await obs.call("GetInputMute", inputUuid=s.uuid))["inputMuted"]]


async def carry(obs: ObsService, needed: dict[str, Source], scene_uuid: str,
                changes: dict[int, bool] | None = None) -> list[Source]:
    """Deixa a cena com o som destas fontes, sem repetir as que já aparecem nela. Devolve as que não estavam lá e foram
    postas. `changes` são itens da cena que mudam junto (a câmera da janelinha, que pode trazer som)."""
    visible = await audible(obs, scene_uuid, off_screen=False, changes=changes)
    return await place(obs, scene_uuid, [source for uuid, source in needed.items() if uuid not in visible],
                       alone=True, changes=changes)


async def place(obs: ObsService, scene_uuid: str, sources: list[Source], *, alone: bool = False,
                changes: dict[int, bool] | None = None) -> list[Source]:
    """Liga as fontes na cena, fora da tela, cada uma uma vez só. `alone`: as outras que estavam ali só pelo som são
    desligadas. Devolve as que não estavam na cena. Tudo muda de uma vez só, junto com `changes`."""
    left, changes = {source.uuid: source for source in sources}, dict(changes or {})
    for item in await read_items(obs, scene_uuid):
        if not item.off_screen:
            continue
        wanted = left.pop(item.uuid, None) is not None
        if item.enabled != wanted and (wanted or alone):
            changes[item.id] = wanted
    for source in left.values():
        changes[await add_item(obs, scene_uuid, source.uuid, {"positionX": OFF_SCREEN_X}, index=0, locked=True,
                               enabled=False)] = True
    await switch_items(obs, scene_uuid, changes)
    return list(left.values())


@dataclass(frozen=True)
class SoundCheck:
    """Resultado da medição do som que está indo ao ar."""

    sources: list[tuple[str, float]]  # nome e pico em dB, do mais alto para o mais baixo

    @property
    def ok(self) -> bool:
        return bool(self.sources) and self.sources[0][1] > SILENCE_DB

    @property
    def text(self) -> str:
        if not self.sources:
            return "Nenhuma fonte de som está tocando no OBS."
        listed = ", ".join(f"{name} ({level:.0f} dB)" for name, level in self.sources[:4] if level > SILENCE_DB)
        return f"Som no ar: {listed}." if self.ok else "As fontes de som do OBS estão em silêncio."


async def measure(obs: ObsService, seconds: float = 1.5) -> SoundCheck:
    """Mede o que está soando agora no OBS: aparelhos globais e fontes da cena no ar."""
    levels = await obs.levels(seconds)
    names = {source.uuid: source.name for source in obs.state.sources}
    in_db = [(names.get(uuid, uuid), 20 * math.log10(peak) if peak > 0 else -100.0) for uuid, peak in levels.items()]
    return SoundCheck(sorted(in_db, key=lambda item: -item[1]))
