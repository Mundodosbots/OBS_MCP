"""O som da rádio não pode parar.

No OBS, uma fonte de som que está dentro de uma cena fica muda quando outra cena vai ao ar. Por isso a cena da arte
leva junto, fora da tela, as fontes com som da cena que está no ar. Só uma vez cada: repetida, soaria dobrada.
"""

from __future__ import annotations

from typing import Any

from obs_mcp.main import client

HAS_AUDIO = 1 << 1  # bit de inputKindCaps
OFF_SCREEN_X = -30000.0  # a posição é a marca do que foi posto só pelo som


def only_sound(item: dict[str, Any]) -> bool:
    return item["sceneItemTransform"]["positionX"] < OFF_SCREEN_X / 2


async def _shown(scene: str, *, ours: bool, changes: dict[int, bool], request: str = "GetSceneItemList",
                 inside: tuple[str, ...] = ()) -> set[str]:
    """Nomes do que está ligado na cena, entrando em cenas e grupos. `ours=False` ignora o que pusemos só pelo som, e
    `changes` diz como ficaria com estes itens da cena ligados ou desligados."""
    names: set[str] = set()
    for item in (await client.execute(request, sceneName=scene))["sceneItems"]:
        name = item["sourceName"]
        enabled = changes.get(item["sceneItemId"], item["sceneItemEnabled"])
        if not enabled or name in inside or (only_sound(item) and not ours):
            continue
        names.add(name)
        if item["isGroup"] or item["sourceType"] == "OBS_SOURCE_TYPE_SCENE":
            nested = "GetGroupSceneItemList" if item["isGroup"] else "GetSceneItemList"
            names |= await _shown(name, ours=ours, changes={}, request=nested, inside=(*inside, scene))
    return names


async def audible(scene: str, *, ours: bool = True, changes: dict[int, bool] | None = None) -> set[str]:
    """Nomes das fontes ligadas na cena que têm som."""
    inputs = {i["inputName"]: i for i in (await client.execute("GetInputList"))["inputs"]}
    found = set()
    for name in await _shown(scene, ours=ours, changes=changes or {}) & set(inputs):
        if not inputs[name].get("inputKindCaps", HAS_AUDIO) & HAS_AUDIO:
            continue
        if inputs[name]["unversionedInputKind"] == "browser_source":  # só tem som no OBS com "Controlar áudio via OBS"
            settings = (await client.execute("GetInputSettings", inputName=name))["inputSettings"]
            if not settings.get("reroute_audio"):
                continue
        found.add(name)
    return found


async def carry(needed: set[str], scene: str, changes: dict[int, bool]) -> None:
    """Deixa a cena com o som destas fontes, e nenhum outro, e liga ou desliga junto os itens de `changes` (a câmera da
    janela, que pode trazer som). Liga antes de desligar: com a cena no ar, nenhum som para no meio."""
    missing, changes = needed - await audible(scene, ours=False, changes=changes), dict(changes)
    for item in (await client.execute("GetSceneItemList", sceneName=scene))["sceneItems"]:
        if not only_sound(item):
            continue
        wanted = item["sourceName"] in missing
        missing.discard(item["sourceName"])
        if item["sceneItemEnabled"] != wanted:
            changes[item["sceneItemId"]] = wanted
    for name in sorted(missing):
        changes[await place(scene, name, {"positionX": OFF_SCREEN_X})] = True
    for item_id, enabled in sorted(changes.items(), key=lambda change: not change[1]):
        await client.execute("SetSceneItemEnabled", sceneName=scene, sceneItemId=item_id, sceneItemEnabled=enabled)


async def place(scene: str, source: str, transform: dict[str, Any]) -> int:
    """Põe a fonte na cena, ainda desligada, para nada piscar no lugar errado."""
    item_id = (await client.execute("CreateSceneItem", sceneName=scene, sourceName=source, sceneItemEnabled=False))["sceneItemId"]
    await client.execute("SetSceneItemTransform", sceneName=scene, sceneItemId=item_id, sceneItemTransform=transform)
    return item_id
