"""Itens das cenas do OBS: leitura (inclusive de cenas e grupos dentro da cena) e posição na tela."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from app.obs.client import NOT_FOUND
from app.obs.service import ObsService
from app.obs.state import Scene, Source

# Fonte colocada por nós só pelo som fica bem fora da tela. A posição é a própria marca: não depende de memória nossa.
OFF_SCREEN_X = -30000.0
_OFF_SCREEN_LIMIT = -10000.0
_LEFT, _RIGHT, _TOP, _BOTTOM = 1, 2, 4, 8  # alinhamento do OBS (0 = centro)


@dataclass(frozen=True)
class Item:
    """Uma fonte (ou cena, ou grupo) dentro de uma cena."""

    id: int
    uuid: str
    name: str
    is_scene: bool
    is_group: bool
    enabled: bool
    index: int
    transform: dict[str, Any]

    @property
    def off_screen(self) -> bool:
        return self.transform["positionX"] <= _OFF_SCREEN_LIMIT

    def visible_area(self, canvas: tuple[int, int]) -> float:
        """Parte da tela que o item ocupa, de 0 a 1."""
        t = self.transform
        if not t["sourceWidth"]:  # só som, ou câmera sem imagem
            return 0.0
        bounded = t["boundsType"] != "OBS_BOUNDS_NONE"
        width, height = (t["boundsWidth"], t["boundsHeight"]) if bounded else (t["width"], t["height"])
        align = t["alignment"]
        left = t["positionX"] - (0 if align & _LEFT else width if align & _RIGHT else width / 2)
        top = t["positionY"] - (0 if align & _TOP else height if align & _BOTTOM else height / 2)
        shown_w = min(left + width, canvas[0]) - max(left, 0)
        shown_h = min(top + height, canvas[1]) - max(top, 0)
        return max(shown_w, 0) * max(shown_h, 0) / (canvas[0] * canvas[1])


@dataclass(frozen=True)
class Shown:
    """Fonte ligada numa cena, com o tamanho que ela tem na tela."""

    source: Source
    area: float
    image: bool = True  # já chegou alguma imagem dela


def _item(data: dict[str, Any]) -> Item:
    return Item(
        id=data["sceneItemId"], uuid=data["sourceUuid"], name=data["sourceName"],
        is_scene=data["sourceType"] == "OBS_SOURCE_TYPE_SCENE", is_group=bool(data["isGroup"]),
        enabled=data["sceneItemEnabled"], index=data["sceneItemIndex"], transform=data["sceneItemTransform"],
    )


async def read_items(obs: ObsService, scene_uuid: str) -> list[Item]:
    """Itens diretos da cena, de baixo para cima."""
    data = await obs.call("GetSceneItemList", sceneUuid=scene_uuid)
    return sorted(map(_item, data["sceneItems"]), key=lambda item: item.index)


async def shown_sources(obs: ObsService, scene_uuid: str, *, off_screen: bool = True,
                        changes: dict[int, bool] | None = None) -> list[Shown]:
    """Todas as fontes ligadas na cena, entrando em cenas e grupos. `off_screen=False` ignora as que pusemos só pelo som;
    `changes` diz como ficaria com estes itens da cena ligados ou desligados."""
    found: list[Shown] = []
    canvas, changes = obs.state.canvas, changes or {}

    async def enter(uuid: str, request: str, area: float, inside: tuple[str, ...]) -> None:
        reply = (await obs.batch((request, {"sceneUuid": uuid})))[0]
        if reply.code == NOT_FOUND:  # apagada neste instante
            return
        for item in map(_item, reply.get()["sceneItems"]):
            enabled = changes.get(item.id, item.enabled) if uuid == scene_uuid else item.enabled
            if not enabled or (item.off_screen and not off_screen):
                continue
            size = area * item.visible_area(canvas)
            if item.is_scene or item.is_group:
                if item.uuid not in inside:
                    nested = "GetGroupSceneItemList" if item.is_group else "GetSceneItemList"
                    await enter(item.uuid, nested, size, (*inside, item.uuid))
            elif source := obs.state.source_by_uuid(item.uuid):
                found.append(Shown(source, size, bool(item.transform["sourceWidth"])))

    await enter(scene_uuid, "GetSceneItemList", 1.0, (scene_uuid,))
    return found


def fit(x: float, y: float, width: float, height: float, *, fill: bool = False) -> dict[str, Any]:
    """Posição e caixa do item. `fill` ocupa a caixa toda e corta o que sobra; sem ele a imagem cabe inteira."""
    return {
        "positionX": float(x), "positionY": float(y), "alignment": _LEFT | _TOP, "rotation": 0.0,
        "scaleX": 1.0, "scaleY": 1.0, "cropLeft": 0, "cropRight": 0, "cropTop": 0, "cropBottom": 0,
        "boundsType": "OBS_BOUNDS_SCALE_OUTER" if fill else "OBS_BOUNDS_SCALE_INNER", "boundsAlignment": 0,
        "boundsWidth": float(width), "boundsHeight": float(height), "cropToBounds": fill,
    }


async def _contents(obs: ObsService, scenes: Iterable[Scene]) -> dict[str, list[Item]]:
    """Os itens de cada cena, e os de cada grupo e cena dentro delas, em qualquer profundidade e mesmo escondidos (por uuid)."""
    found: dict[str, list[Item]] = {}
    pending = [(scene.uuid, "GetSceneItemList") for scene in scenes]
    while pending:
        uuid, request = pending.pop()
        if uuid in found:
            continue
        reply = (await obs.batch((request, {"sceneUuid": uuid})))[0]
        found[uuid] = [] if reply.code == NOT_FOUND else [_item(item) for item in reply.get()["sceneItems"]]  # apagada agora
        pending += [(item.uuid, "GetGroupSceneItemList" if item.is_group else "GetSceneItemList")
                    for item in found[uuid] if item.is_scene or item.is_group]
    return found


async def scenes_inside(obs: ObsService, scene: Scene | None) -> set[str]:
    """A cena e todas as que estão dentro dela (uuid)."""
    return set(await _contents(obs, [scene] if scene else []))


async def delete_source(obs: ObsService, source: Source) -> None:
    """Apaga a fonte do OBS. Só `RemoveInput` a deixa, com o nome ocupado, nas cenas que não estão aparecendo."""
    places = [{"sceneUuid": uuid, "sceneItemId": item.id} for uuid, items in (await _contents(obs, obs.state.scenes)).items()
              for item in items if item.uuid == source.uuid]
    removed, *_ = await obs.batch(("RemoveInput", {"inputUuid": source.uuid}),
                                  *(("RemoveSceneItem", place) for place in places))
    removed.get()


async def add_item(obs: ObsService, scene_uuid: str, source_uuid: str, transform: dict[str, Any], *,
                   index: int | None = None, locked: bool = False, enabled: bool = True) -> int:
    """Põe a fonte na cena. Só liga depois de posicionar, para nada piscar no lugar errado."""
    item_id = (await obs.call("CreateSceneItem", sceneUuid=scene_uuid, sourceUuid=source_uuid,
                              sceneItemEnabled=False))["sceneItemId"]
    where = {"sceneUuid": scene_uuid, "sceneItemId": item_id}
    steps = [("SetSceneItemTransform", {**where, "sceneItemTransform": transform})]
    if index is not None:
        steps.append(("SetSceneItemIndex", {**where, "sceneItemIndex": index}))
    if locked:
        steps.append(("SetSceneItemLocked", {**where, "sceneItemLocked": True}))
    if enabled:
        steps.append(("SetSceneItemEnabled", {**where, "sceneItemEnabled": True}))
    for reply in await obs.batch(*steps):
        reply.get()
    return item_id


async def enable_item(obs: ObsService, scene_uuid: str, item_id: int, enabled: bool) -> None:
    await switch_items(obs, scene_uuid, {item_id: enabled})


async def switch_items(obs: ObsService, scene_uuid: str, changes: dict[int, bool]) -> None:
    """Liga e desliga itens numa viagem só, ligando primeiro: a fonte que troca de lugar não fica muda no meio."""
    steps = [("SetSceneItemEnabled", {"sceneUuid": scene_uuid, "sceneItemId": item_id, "sceneItemEnabled": enabled})
             for item_id, enabled in sorted(changes.items(), key=lambda change: not change[1])]
    for reply in await obs.batch(*steps) if steps else []:
        reply.get()
