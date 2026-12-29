"""Filtros de uma fonte: cor, recorte, chroma key e tratamento do som. Valem em todas as cenas em que ela está."""

from __future__ import annotations

from typing import Any

from app.obs.client import ObsError
from app.obs.resolver import fold
from app.obs.service import ObsService
from app.obs.state import Scene, Source

# Nome daqui → tipo no OBS, nome que o filtro ganha e se é de som
KINDS: dict[str, tuple[str, str, bool]] = {
    "cor": ("color_filter_v2", "Correção de cor", False),
    "chroma_key": ("chroma_key_filter_v2", "Chroma key", False),
    "recorte": ("crop_filter", "Recorte", False),
    "nitidez": ("sharpness_filter_v2", "Nitidez", False),
    "ganho": ("gain_filter", "Ganho", True),
    "ruido": ("noise_suppress_filter_v2", "Redução de ruído", True),
    "porta_de_ruido": ("noise_gate_filter", "Porta de ruído", True),
    "compressor": ("compressor_filter", "Compressor", True),
    "limitador": ("limiter_filter", "Limitador", True),
}
_NOT_IN_DEFAULTS = {"crop_filter": {"left", "right", "top", "bottom", "cx", "cy"}}


async def read(obs: ObsService, thing: Scene | Source) -> list[dict[str, Any]]:
    labels = {kind: name for name, (kind, _title, _sound) in KINDS.items()}
    found = (await obs.call("GetSourceFilterList", sourceUuid=thing.uuid))["filters"]
    return [{"nome": f["filterName"], "tipo": labels.get(f["filterKind"], f["filterKind"]), "ligado": f["filterEnabled"],
             "ajustes": f["filterSettings"]} for f in found]


async def _find(obs: ObsService, thing: Scene | Source, kind: str, name: str) -> str:
    """O nome do filtro no OBS: pelo nome dado ou, sem ele, pelo tipo ('' = não há)."""
    return next((f["nome"] for f in await read(obs, thing)
                 if (fold(f["nome"]) == fold(name) if name else f["tipo"] == kind)), "")


async def check(obs: ObsService, thing: Scene | Source, kind: str, settings: dict[str, Any]) -> None:
    """Recusa um filtro que não existe, que não serve para esta fonte ou que não tem esses ajustes."""
    if kind not in KINDS:
        raise ObsError(f"Diga o tipo do filtro: {', '.join(KINDS)}.")
    obs_kind, _title, sound = KINDS[kind]
    if sound and not (isinstance(thing, Source) and thing.has_audio):
        raise ObsError(f"'{thing.name}' não tem som para esse filtro tratar.")
    if not sound and isinstance(thing, Source) and not thing.has_video:
        raise ObsError(f"'{thing.name}' não tem imagem para esse filtro tratar.")
    known = set((await obs.call("GetSourceFilterDefaultSettings", filterKind=obs_kind))["defaultFilterSettings"])
    known |= _NOT_IN_DEFAULTS.get(obs_kind, set())
    if unknown := sorted(set(settings) - known):
        raise ObsError(f"O filtro {kind} não tem o ajuste {', '.join(unknown)}. Ajustes: {', '.join(sorted(known))}.")


async def put(obs: ObsService, thing: Scene | Source, kind: str, settings: dict[str, Any], *, name: str = "") -> str:
    """Põe o filtro ou, se ele já está na fonte, muda só os ajustes dados."""
    await check(obs, thing, kind, settings)
    obs_kind, title, _sound = KINDS[kind]
    if existing := await _find(obs, thing, kind, name):
        await obs.call("SetSourceFilterSettings", sourceUuid=thing.uuid, filterName=existing, filterSettings=settings,
                       overlay=True)
        await obs.call("SetSourceFilterEnabled", sourceUuid=thing.uuid, filterName=existing, filterEnabled=True)
        return f"Filtro '{existing}' de '{thing.name}' ajustado."
    await obs.call("CreateSourceFilter", sourceUuid=thing.uuid, filterName=name or title, filterKind=obs_kind,
                   filterSettings=settings)
    return f"Filtro '{name or title}' posto em '{thing.name}'."


async def enable(obs: ObsService, thing: Scene | Source, kind: str, name: str, on: bool) -> str:
    found = await require(obs, thing, kind, name)
    await obs.call("SetSourceFilterEnabled", sourceUuid=thing.uuid, filterName=found, filterEnabled=on)
    return f"Filtro '{found}' de '{thing.name}' {'ligado' if on else 'desligado'}."


async def remove(obs: ObsService, thing: Scene | Source, kind: str, name: str) -> str:
    found = await require(obs, thing, kind, name)
    await obs.call("RemoveSourceFilter", sourceUuid=thing.uuid, filterName=found)
    return f"Filtro '{found}' tirado de '{thing.name}'."


async def require(obs: ObsService, thing: Scene | Source, kind: str, name: str) -> str:
    """O nome do filtro no OBS, que precisa estar nesta fonte."""
    if found := await _find(obs, thing, kind, name):
        return found
    names = ", ".join(f"'{f['nome']}'" for f in await read(obs, thing)) or "nenhum"
    raise ObsError(f"'{thing.name}' não tem esse filtro. Filtros dela: {names}.")
