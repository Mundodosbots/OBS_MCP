"""O som da rádio não pode parar.

No OBS, uma fonte de som que está dentro de uma cena fica muda quando outra cena vai ao ar. Por isso a cena da arte
leva junto, fora da tela, as fontes com som da cena que está no ar. Só uma vez cada: repetida, soaria dobrada.
"""

from __future__ import annotations

from typing import Any

from obs_mcp.main import client

HAS_AUDIO = 1 << 1  # bit de inputKindCaps
OFF_SCREEN_X = -30000.0  # a posição é a marca do que foi posto só pelo som


def _only_sound(item: dict[str, Any]) -> bool:
    return item["sceneItemTransform"]["positionX"] < OFF_SCREEN_X / 2


async def _shown(scene: str, *, ours: bool, request: str = "GetSceneItemList", inside: tuple[str, ...] = ()) -> set[str]:
    """Nomes do que está ligado na cena, entrando em cenas e grupos. `ours=False` ignora o que pusemos só pelo som."""
    names: set[str] = set()
    for item in (await client.execute(request, sceneName=scene))["sceneItems"]:
        name = item["sourceName"]
        if not item["sceneItemEnabled"] or name in inside or (_only_sound(item) and not ours):
            continue
        names.add(name)
        if item["isGroup"] or item["sourceType"] == "OBS_SOURCE_TYPE_SCENE":
            nested = "GetGroupSceneItemList" if item["isGroup"] else "GetSceneItemList"
            names |= await _shown(name, ours=ours, request=nested, inside=(*inside, scene))
    return names


async def _audible(scene: str, inputs: dict[str, dict[str, Any]], *, ours: bool = True) -> set[str]:
    found = set()
    for name in await _shown(scene, ours=ours) & set(inputs):
        if not inputs[name].get("inputKindCaps", HAS_AUDIO) & HAS_AUDIO:
            continue
        if inputs[name]["unversionedInputKind"] == "browser_source":  # só tem som no OBS com "Controlar áudio via OBS"
            settings = (await client.execute("GetInputSettings", inputName=name))["inputSettings"]
            if not settings.get("reroute_audio"):
                continue
        found.add(name)
    return found


async def carry(on_air: str, scene: str) -> list[str]:
    """Deixa a cena com o mesmo som da que está no ar. Devolve os nomes das fontes."""
    inputs = {i["inputName"]: i for i in (await client.execute("GetInputList"))["inputs"]}
    needed = await _audible(on_air, inputs)
    missing = needed - await _audible(scene, inputs, ours=False)
    for item in (await client.execute("GetSceneItemList", sceneName=scene))["sceneItems"]:
        if not _only_sound(item):
            continue
        wanted = item["sourceName"] in missing
        missing.discard(item["sourceName"])
        if item["sceneItemEnabled"] != wanted:
            await client.execute("SetSceneItemEnabled", sceneName=scene, sceneItemId=item["sceneItemId"], sceneItemEnabled=wanted)
    for name in sorted(missing):
        await place(scene, name, {"positionX": OFF_SCREEN_X})
    return sorted(needed)


async def place(scene: str, source: str, transform: dict[str, Any]) -> None:
    """Põe a fonte na cena. Só liga depois de posicionar, para nada piscar no lugar errado."""
    item = {"sceneName": scene, "sceneItemId": (await client.execute(
        "CreateSceneItem", sceneName=scene, sourceName=source, sceneItemEnabled=False))["sceneItemId"]}
    await client.execute("SetSceneItemTransform", **item, sceneItemTransform=transform)
    await client.execute("SetSceneItemEnabled", **item, sceneItemEnabled=True)
