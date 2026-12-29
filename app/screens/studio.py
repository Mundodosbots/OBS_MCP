"""Montagem no OBS a pedido de um agente: cenas, telas em HTML, câmeras, imagens e vídeos.

Nada aqui troca a cena do ar, nem mexe na transmissão, na gravação ou no modo automático. Uma operação que falha no meio
desfaz só o que ela mesma criou. Mudar algo que está no ar, que já existia ou que um programa usa depende do sim de uma
pessoa: quem pergunta é a tool, com o motivo que `why_ask` dá.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from app import control, settings_store
from app.arts import service as arts
from app.db.models import Screen
from app.net import DownloadError, public_addresses
from app.obs import devices, photo, resolver, scenes, sound
from app.obs.client import ObsError
from app.obs.items import Item, delete_source, fit, read_items, scenes_inside, shown_sources
from app.obs.service import ObsService
from app.obs.state import ObsState, Scene, Source
from app.programs import service as programs
from app.screens import service
from app.screens.service import Change, Checked, ScreenError
from app.screens.watch import refresh_page
from app.settings_store import KEY_MADE_SCENES
from app.timeutil import now_local

if TYPE_CHECKING:
    from app.services import Services

log = logging.getLogger(__name__)

BOUNDS = {"conter": "OBS_BOUNDS_SCALE_INNER", "preencher": "OBS_BOUNDS_SCALE_OUTER", "esticar": "OBS_BOUNDS_STRETCH"}
# O OBS põe este CSS nas páginas de fora: sem ele, o fundo delas sai branco
CLEAR_CSS = "body { background-color: rgba(0, 0, 0, 0); margin: 0px auto; overflow: hidden; }"
KEPT = ("positionX", "positionY", "rotation", "scaleX", "scaleY", "alignment", "boundsType", "boundsAlignment", "boundsWidth",
        "boundsHeight", "cropLeft", "cropRight", "cropTop", "cropBottom", "cropToBounds")
MAX_NAME = 120
FIRST_IMAGE_S = 15.0  # espera pela imagem de uma câmera nova: até ela chegar, o tamanho da fonte é zero
CHANGED_S = 1.0  # a fonte que troca de aparelho segura a imagem antiga por um instante


@dataclass
class Result:
    """Resposta de uma operação: a frase para a pessoa e os dados para o agente."""

    text: str
    data: dict[str, Any] = field(default_factory=dict)
    scene: Scene | None = None  # a que vale a pena fotografar


class Undo:
    """O que desfazer se a operação falhar, for cancelada ou passar do tempo: só o que ela mesma fez."""

    def __init__(self) -> None:
        self._steps: list[Callable[[], Awaitable[Any]]] = []

    def add(self, step: Callable[[], Awaitable[Any]]) -> None:
        self._steps.append(step)

    async def __aenter__(self) -> Undo:
        return self

    async def __aexit__(self, failed: type[BaseException] | None, *_rest: object) -> None:
        if failed is None:
            return
        for step in reversed(self._steps):
            try:
                await step()
            except Exception as exc:  # noqa: BLE001 - desfaz o que der
                log.warning("Não deu para desfazer um passo: %s", exc)


# -------------------------------------------------------------------- de quem é
def is_ours(scene: Scene) -> bool:
    return scene.uuid in settings_store.get_raw(KEY_MADE_SCENES, [])


def _made(scene: Scene) -> None:
    known = [uuid for uuid in settings_store.get_raw(KEY_MADE_SCENES, []) if uuid != scene.uuid]
    settings_store.set_raw(KEY_MADE_SCENES, [*known, scene.uuid])


async def why_ask(services: Services, scene: Scene) -> str:
    """Por que mexer nesta cena depende do sim de alguém ('' = é um rascunho feito por aqui, fora do ar)."""
    state = await services.obs.fresh()
    if scene.uuid in await scenes_inside(services.obs, state.program):
        return "que está NO AR"
    if used := programs.with_scene(scene.uuid, scene.name):
        return f"que é a tela do programa '{used[0].name}'"
    return "" if is_ours(scene) else "que já existia no OBS"


async def scenes_with(obs: ObsService, uuid: str) -> list[tuple[Scene, Item]]:
    """Cenas em que a fonte está (direto, sem contar as que a trazem dentro de outra cena), com o item dela."""
    return [(scene, item) for scene in obs.state.scenes for item in await read_items(obs, scene.uuid) if item.uuid == uuid]


async def why_ask_screen(services: Services, screen: Screen) -> str:
    """O mesmo, para o conteúdo de uma tela: basta uma das cenas em que ela aparece."""
    state = await services.obs.fresh()
    if state.source_by_uuid(screen.source_uuid) is None:
        return ""
    places = [scene for scene, _item in await scenes_with(services.obs, screen.source_uuid)]
    on_air = await scenes_inside(services.obs, state.program)
    if any(scene.uuid in on_air for scene in places):
        return "que está NO AR"
    used = next((p for scene in places for p in programs.with_scene(scene.uuid, scene.name)), None)
    return f"que está pronta e em uso no programa '{used.name}'" if used else ""


def clean_name(name: str, what: str) -> str:
    name = " ".join(name.split())
    if not name:
        raise ObsError(f"Diga o nome da {what}.")
    if len(name) > MAX_NAME:
        raise ObsError(f"O nome da {what} é grande demais: use até {MAX_NAME} letras.")
    return name


def _same_name(state: ObsState, name: str) -> Scene | Source | None:
    wanted = resolver.fold(name)
    return next((thing for thing in (*state.scenes, *state.sources) if resolver.fold(thing.name) == wanted), None)


# ------------------------------------------------------------------------- cenas
async def create_scene(services: Services, name: str) -> Result:
    """Cria a cena vazia, já com o som da rádio. Se ela existe, devolve a que existe."""
    name = clean_name(name, "cena")
    async with services.building, Undo() as undo:
        state = await services.obs.fresh()
        existing = _same_name(state, name)
        if isinstance(existing, Source):
            raise ObsError(f"Já existe no OBS uma fonte chamada '{existing.name}': o OBS não deixa uma cena ter o mesmo nome.")
        if existing:
            return Result(f"A cena '{existing.name}' já existe. Nada foi criado nem mudado.",
                          {"situacao": "ja_existia", "cena": _scene_data(existing)})
        scene = await _new_scene(services, name, undo)
        carried = await keep_sound(services, scene)
    return Result(f"Cena '{scene.name}' criada, fora do ar.{_sound_text(carried)}",
                  {"situacao": "criada", "cena": _scene_data(scene), "som_da_radio": [s.name for s in carried]})


async def _new_scene(services: Services, name: str, undo: Undo) -> Scene:
    obs = services.obs
    scene = Scene((await obs.call("CreateScene", sceneName=name))["sceneUuid"], name)
    undo.add(lambda: obs.call("RemoveScene", sceneUuid=scene.uuid))
    _made(scene)
    await obs.fresh()
    return scene


async def duplicate_scene(services: Services, ref: str, name: str) -> Result:
    """Cópia da cena: as fontes são as mesmas, a posição de cada uma é só da cópia."""
    name, obs = clean_name(name, "cena nova"), services.obs
    async with services.building, Undo() as undo:
        state = await obs.fresh()
        original = resolver.find_scene(state, ref)
        if taken := _same_name(state, name):
            raise ObsError(f"Já existe no OBS '{taken.name}': escolha outro nome para a cópia.")
        copy, skipped = await _new_scene(services, name, undo), []
        for item in await read_items(obs, original.uuid):
            if item.is_group:  # um grupo só pode existir numa cena
                skipped.append(item.name)
                continue
            # sem o nome, o OBS 32 ignora o uuid do destino, calado, e põe a cópia na própria cena original
            made = await obs.call("DuplicateSceneItem", sceneUuid=original.uuid, sceneItemId=item.id,
                                  destinationSceneUuid=copy.uuid, destinationSceneName=copy.name)
            await obs.call("SetSceneItemEnabled", sceneUuid=copy.uuid, sceneItemId=made["sceneItemId"],
                           sceneItemEnabled=item.enabled)
        await keep_sound(services, copy)
    left = f" Ficaram de fora os grupos: {', '.join(skipped)}." if skipped else ""
    return Result(f"Cena '{copy.name}' criada, igual a '{original.name}', fora do ar.{left}",
                  {"situacao": "criada", "cena": _scene_data(copy), "grupos_de_fora": skipped}, copy)


async def rename(services: Services, ref: str, name: str) -> Result:
    """Muda o nome de uma cena, de uma fonte ou de uma tela."""
    name = clean_name(name, "cena ou fonte")
    async with services.building:
        state, thing = await renamable(services, ref)
        other = _same_name(state, name)
        if other and other != thing:
            raise ObsError(f"Já existe no OBS '{other.name}': escolha outro nome.")
        if isinstance(thing, Scene):
            await services.obs.call("SetSceneName", sceneUuid=thing.uuid, newSceneName=name)
        else:
            screen = next((s for s in service.list_screens() if s.source_uuid == thing.uuid), None)
            await services.obs.call("SetInputName", inputUuid=thing.uuid, newInputName=name)
            if screen:
                service.update(screen.id, name=name)
        await services.obs.refresh()
    return Result(f"'{thing.name}' agora se chama '{name}'.", {"situacao": "ok", "antes": thing.name, "agora": name})


async def renamable(services: Services, ref: str) -> tuple[ObsState, Scene | Source]:
    state = await services.obs.fresh()
    thing = find_thing(state, ref)
    ours = [scene for role in resolver.SYSTEM_ROLES if (scene := resolver.system_scene(state, settings_store.roles(), role))]
    if thing in ours or any(thing.name == f"{scene.name} ({part.suffix})" for scene in ours
                            for parts in scenes.RECIPES.values() for part in parts):
        raise ObsError(f"'{thing.name}' é do sistema, que o reconhece pelo nome: esse não pode mudar.")
    return state, thing


def _scene_data(scene: Scene) -> dict[str, str]:
    return {"nome": scene.name, "id": scene.uuid}


async def keep_sound(services: Services, scene: Scene) -> list[Source]:
    """Deixa a cena com o som da rádio, fora da tela: quando ela entrar no ar, nada para de tocar. Devolve o que pôs."""
    obs = services.obs
    radio = control.radio_camera(await obs.fresh(), target=scene)
    if radio is None:
        return []
    return await sound.carry(obs, await sound.audible(obs, radio.uuid), scene.uuid)


def _sound_text(carried: list[Source]) -> str:
    return f" Ela já leva o som da rádio ({', '.join(source.name for source in carried)})." if carried else ""


# ----------------------------------------------------------------------- posição
@dataclass(frozen=True)
class Place:
    """Onde e como uma fonte aparece numa cena, em pontos da tela do OBS. Só mexe nesta cena."""

    x: float | None = None
    y: float | None = None
    width: float | None = None
    height: float | None = None
    fit: str | None = None  # conter | preencher | esticar
    crop: tuple[int | None, ...] = (None,) * 4  # esquerda, direita, topo, base, em pontos da própria fonte
    rotation: float | None = None
    layer: int | None = None  # 0 = atrás de tudo; None = na frente (nova) ou onde está
    visible: bool | None = None

    def new(self, canvas: tuple[int, int], size: tuple[float, float] = (0, 0)) -> dict[str, Any]:
        """Posição de uma fonte que está entrando. Sem tamanho, ela ocupa dali até o fim da tela."""
        x, y, (width, height) = self.x or 0, self.y or 0, size
        ratio = height / width if width and height else None
        box_w = self.width or (self.height / ratio if self.height and ratio else max(canvas[0] - x, 1))
        box_h = self.height or (self.width * ratio if self.width and ratio else max(canvas[1] - y, 1))
        return self._crop({**fit(x, y, box_w, box_h), **self._bounds(self.fit or "conter"), "rotation": self.rotation or 0.0})

    def change(self, now: dict[str, Any], canvas: tuple[int, int]) -> dict[str, Any]:
        """Só o que foi pedido muda; o resto fica como está."""
        if now["positionX"] <= -10000:  # estava na cena só pelo som: entra na tela como uma fonte nova
            return self.new(canvas, (now["sourceWidth"], now["sourceHeight"]))
        changes: dict[str, Any] = {}
        if self.x is not None:
            changes["positionX"] = float(self.x)
        if self.y is not None:
            changes["positionY"] = float(self.y)
        if self.rotation is not None:
            changes["rotation"] = float(self.rotation)
        if self.width or self.height or self.fit:
            free = now["boundsType"] == "OBS_BOUNDS_NONE"
            width, height = (now["width"], now["height"]) if free else (now["boundsWidth"], now["boundsHeight"])
            ratio = height / width if width and height else None
            box_w = self.width or (self.height / ratio if self.height and ratio else width or canvas[0])
            box_h = self.height or (self.width * ratio if self.width and ratio else height or canvas[1])
            changes |= {"boundsWidth": float(max(box_w, 1)), "boundsHeight": float(max(box_h, 1)), "scaleX": 1.0, "scaleY": 1.0}
            if self.fit or free:
                changes |= self._bounds(self.fit or "conter")
        return self._crop(changes)

    @staticmethod
    def _bounds(kind: str) -> dict[str, Any]:
        return {"boundsType": BOUNDS[kind], "boundsAlignment": 0, "cropToBounds": kind == "preencher"}

    def _crop(self, transform: dict[str, Any]) -> dict[str, Any]:
        sides = zip(("cropLeft", "cropRight", "cropTop", "cropBottom"), self.crop, strict=True)
        return transform | {side: size for side, size in sides if size is not None}


def find_thing(state: ObsState, ref: str) -> Scene | Source:
    """Uma fonte ou uma cena, que também pode entrar dentro de outra."""
    return resolver.find([*state.sources, *state.scenes], ref, "fonte ou cena")


async def put(services: Services, scene: Scene, uuid: str, place: Place, undo: Undo, *,
              fresh: bool = False) -> tuple[Item, bool]:
    """Põe a fonte na cena, ou muda a que já está lá. Devolve o item e se ele é novo. `fresh`: a fonte acabou de ser criada
    nesta cena e ainda não tem lugar."""
    obs, canvas = services.obs, services.obs.state.canvas
    items = await read_items(obs, scene.uuid)
    item = min((i for i in items if i.uuid == uuid), key=lambda i: i.off_screen, default=None)
    created = item is None
    if created:
        where = {"sceneUuid": scene.uuid, "sceneItemId": (await obs.call(
            "CreateSceneItem", sceneUuid=scene.uuid, sourceUuid=uuid, sceneItemEnabled=False))["sceneItemId"]}
        undo.add(lambda: obs.call("RemoveSceneItem", **where))
        size = (await obs.call("GetSceneItemTransform", **where))["sceneItemTransform"]
        transform, enabled = place.new(canvas, (size["sourceWidth"], size["sourceHeight"])), place.visible is not False
    elif fresh:
        where, size = {"sceneUuid": scene.uuid, "sceneItemId": item.id}, item.transform
        transform, enabled = place.new(canvas, (size["sourceWidth"], size["sourceHeight"])), place.visible is not False
    else:
        where, was_sound = {"sceneUuid": scene.uuid, "sceneItemId": item.id}, item.off_screen
        undo.add(lambda: _put_back(obs, scene, item))
        transform = place.change(item.transform, canvas)
        enabled = place.visible if place.visible is not None else (True if was_sound else None)
        if was_sound:
            await obs.call("SetSceneItemLocked", **where, sceneItemLocked=False)
            place = replace(place, layer=len(items) - 1) if place.layer is None else place
    if transform:
        await obs.call("SetSceneItemTransform", **where, sceneItemTransform=transform)
    if place.layer is not None:
        last = len(items) if created else len(items) - 1
        await obs.call("SetSceneItemIndex", **where, sceneItemIndex=min(place.layer, last))
    if enabled is not None:
        await obs.call("SetSceneItemEnabled", **where, sceneItemEnabled=enabled)
    now = next(i for i in await read_items(obs, scene.uuid) if i.id == where["sceneItemId"])
    return now, created


async def _put_back(obs: ObsService, scene: Scene, item: Item) -> None:
    where = {"sceneUuid": scene.uuid, "sceneItemId": item.id}
    kept = {key: value for key, value in item.transform.items() if key in KEPT}
    if kept["boundsType"] == "OBS_BOUNDS_NONE":  # sem caixa, o OBS informa tamanho 0 e não aceita de volta
        kept = {key: value for key, value in kept.items() if key not in ("boundsWidth", "boundsHeight")}
    await obs.batch(("SetSceneItemTransform", {**where, "sceneItemTransform": kept}),
                    ("SetSceneItemIndex", {**where, "sceneItemIndex": item.index}),
                    ("SetSceneItemEnabled", {**where, "sceneItemEnabled": item.enabled}))


def _item_data(item: Item) -> dict[str, Any]:
    t = item.transform
    bounded = t["boundsType"] != "OBS_BOUNDS_NONE"
    return {"nome": item.name, "id": item.uuid, "item": item.id, "x": t["positionX"], "y": t["positionY"],
            "largura": t["boundsWidth"] if bounded else t["width"], "altura": t["boundsHeight"] if bounded else t["height"],
            "ajuste": next((name for name, kind in BOUNDS.items() if kind == t["boundsType"]), "livre"),
            "camada": item.index, "visivel": item.enabled}


async def _finish(services: Services, scene: Scene) -> None:
    """Depois de mexer numa cena: o som da rádio continua nela e, no ar com o modo estúdio, a mudança aparece."""
    if is_ours(scene):
        await keep_sound(services, scene)
    await control.show_now(services, scene)


# ----------------------------------------------------------------- fonte que existe
async def add_existing(services: Services, scene_ref: str, source_ref: str, place: Place) -> Result:
    """Põe numa cena uma fonte que já existe no OBS (câmera, NDI, imagem, vídeo, som, outra cena)."""
    obs = services.obs
    async with services.building, Undo() as undo:
        state = await obs.fresh()
        scene = resolver.find_scene(state, scene_ref)
        screen = service.by_name(source_ref)
        if screen and state.source_by_uuid(screen.source_uuid) is None and _same_name(state, screen.name) is None:
            item = await new_source(services, screen, scene, place, undo)  # a tela existe, mas saiu do OBS
            await _finish(services, scene)
            return Result(f"A tela '{screen.name}' voltou para o OBS, na cena '{scene.name}'.",
                          {"situacao": "adicionada", "cena": _scene_data(scene), "fonte": _item_data(item)}, scene)
        thing = find_thing(state, source_ref)
        uuid, name, note = thing.uuid, thing.name, ""
        if name in state.global_audio:
            raise ObsError(f"'{name}' já toca em todas as cenas, por Configurações > Áudio do OBS: posta aqui também, o som "
                           "sairia dobrado.")
        if isinstance(thing, Scene):
            if thing == scene or scene.uuid in await scenes_inside(obs, thing):
                raise ObsError(f"A cena '{scene.name}' não pode ficar dentro dela mesma.")
            if resolver.camera_role(state, settings_store.roles(), thing):
                uuid, name = await scenes.camera_source(obs, thing, dark=True)  # só a imagem, sem o letreiro
                note = f" De '{thing.name}' veio só a imagem da câmera ('{name}')." if uuid != thing.uuid else ""
        direct = {item.uuid for item in await read_items(obs, scene.uuid)}
        inside = {shown.source.uuid for shown in await shown_sources(obs, scene.uuid)}
        if uuid in inside - direct and (source := state.source_by_uuid(uuid)) and source.has_audio:
            raise ObsError(f"'{name}' já toca em '{scene.name}', dentro de outra cena que está nela: posta de novo, o som sairia "
                           "dobrado.")
        item, created = await put(services, scene, uuid, place, undo)
        await _finish(services, scene)
    done = "adicionada" if created else "ajustada"
    return Result(f"'{name}' {'entrou na' if created else 'já estava na cena e mudou de lugar: está na'} cena '{scene.name}'."
                  f"{note}{_place_text(item)}",
                  {"situacao": done, "cena": _scene_data(scene), "fonte": _item_data(item)}, scene)


async def adjust(services: Services, scene_ref: str, source_ref: str, place: Place) -> Result:
    """Muda posição, tamanho, corte, camada ou visibilidade de uma fonte dentro de uma cena."""
    async with services.building, Undo() as undo:
        scene, item = await item_in(services, scene_ref, source_ref)
        item, _created = await put(services, scene, item.uuid, place, undo)
        await _finish(services, scene)
    return Result(f"'{item.name}' ajustada na cena '{scene.name}'.{_place_text(item)}",
                  {"situacao": "ajustada", "cena": _scene_data(scene), "fonte": _item_data(item)}, scene)


async def item_in(services: Services, scene_ref: str, source_ref: str) -> tuple[Scene, Item]:
    scene = resolver.find_scene(await services.obs.fresh(), scene_ref)
    items = {item.uuid: item for item in await read_items(services.obs, scene.uuid)}
    return scene, resolver.find(list(items.values()), source_ref, f"fonte na cena '{scene.name}'")


async def take_out(services: Services, scene_ref: str, source_ref: str) -> Result:
    """Tira a fonte de uma cena. Nas outras ela continua; se era a única, o OBS a apaga."""
    async with services.building:
        scene, chosen = await item_in(services, scene_ref, source_ref)
        elsewhere = [s for s, _item in await scenes_with(services.obs, chosen.uuid) if s != scene]
        source = services.obs.state.source_by_uuid(chosen.uuid)
        if not elsewhere and source:
            screen = next((s for s in service.list_screens() if s.source_uuid == source.uuid), None)
            if screen is None:
                raise ObsError(f"'{source.name}' só está nesta cena: tirada daqui, o OBS a apagaria. Para isso use "
                               "remover_fonte, ou esconda com mostrar_fonte.")
        for item in await read_items(services.obs, scene.uuid):
            if item.uuid == chosen.uuid:
                await services.obs.call("RemoveSceneItem", sceneUuid=scene.uuid, sceneItemId=item.id)
        await _finish(services, scene)
    return Result(f"'{chosen.name}' saiu da cena '{scene.name}'.", {"situacao": "ok", "cena": _scene_data(scene)}, scene)


def _place_text(item: Item) -> str:
    data = _item_data(item)
    hidden = "" if item.enabled else " Está escondida."
    return f" Posição {data['x']:g},{data['y']:g}, tamanho {data['largura']:g}x{data['altura']:g}, camada {data['camada']}.{hidden}"


# ----------------------------------------------------------------- telas em HTML
def _browser(screen: Screen) -> dict[str, Any]:
    """Configuração da fonte "Navegador". A página não ganha controle nenhum sobre o OBS (`webpage_control_level`).
    O som: numa tela nossa quem o segura é o vivo.js; uma página de fora passa pelo mixer do OBS, muda (`_hush`)."""
    return {
        "is_local_file": False, "url": service.address(screen), "width": screen.width, "height": screen.height,
        "fps_custom": True, "fps": screen.fps, "css": CLEAR_CSS if screen.url and screen.transparent else "",
        "shutdown": screen.restart, "restart_when_active": False, "reroute_audio": screen.sound or bool(screen.url),
        "webpage_control_level": 0,
    }


async def _hush(obs: ObsService, screen: Screen) -> None:
    if screen.url or screen.sound:
        await obs.call("SetInputMute", inputUuid=screen.source_uuid, inputMuted=not screen.sound)


async def public_page(url: str) -> str:
    """Endereço de uma página de fora, conferido: só https e só site público."""
    try:
        parsed = httpx.URL(url.strip())
        if parsed.scheme != "https":
            raise ObsError("Use um endereço https:// ou mande o HTML da tela.")
        await public_addresses(parsed)
    except (httpx.InvalidURL, DownloadError) as exc:
        raise ObsError(f"Esse endereço não serve. {exc}") from exc
    return str(parsed)


async def new_source(services: Services, screen: Screen, scene: Scene, place: Place, undo: Undo) -> Item:
    """Cria no OBS a fonte da tela, dentro da cena. Só liga depois de posicionada."""
    obs = services.obs
    made = await obs.call("CreateInput", sceneUuid=scene.uuid, inputName=screen.name, inputKind="browser_source",
                          inputSettings=_browser(screen), sceneItemEnabled=False)
    source = Source(made["inputUuid"], screen.name, "browser_source")
    undo.add(lambda: delete_source(obs, source))
    service.update(screen.id, source_uuid=source.uuid)
    screen.source_uuid = source.uuid
    await _hush(obs, screen)
    await obs.fresh()
    canvas = obs.state.canvas
    size = {"width": min(screen.width, canvas[0]), "height": min(screen.height, canvas[1])}
    place = replace(place, width=place.width or size["width"], height=place.height or size["height"])
    item, _created = await put(services, scene, source.uuid, replace(place, visible=place.visible is not False), undo)
    return item


def _taken(state: ObsState, name: str) -> None:
    """Uma tela nova não pode tomar o nome de algo que já existe no OBS."""
    if screen := service.by_name(name):
        raise ScreenError(f"Já existe uma tela chamada '{name}'" + (
            ": escolha outro nome, ou mude a que existe com editar_tela." if state.source_by_uuid(screen.source_uuid) else
            ", que não está em nenhuma cena do OBS. Para usá-la de novo, chame obs_live_adicionar_fonte_existente."))
    if other := _same_name(state, name):
        what = "uma cena" if isinstance(other, Scene) else "uma fonte que não foi feita por aqui"
        raise ObsError(f"Já existe no OBS {what} chamada '{other.name}': escolha outro nome para a tela.")


async def create_screen(services: Services, scene_ref: str, name: str, place: Place, *, checked: Checked | None = None,
                        url: str = "", by: str = "", **options: Any) -> Result:
    """Cria a tela e a põe na cena. `options`: width, height, fps, transparent, sound, restart e program_id."""
    name, obs = clean_name(name, "tela"), services.obs
    url = await public_page(url) if url else ""
    async with services.building, Undo() as undo:
        state = await obs.fresh()
        scene = resolver.find_scene(state, scene_ref)
        _taken(state, name)
        screen = service.create(name, html=checked.html if checked else "", url=url, by=by, **options)
        undo.add(lambda: asyncio.to_thread(service.remove, screen.id))
        item = await new_source(services, screen, scene, place, undo)
        await _finish(services, scene)
    return Result(
        f"Tela '{screen.name}' criada na cena '{scene.name}'.{_place_text(item)}"
        f"{await _window_text(obs, screen, checked, scene)}{_warn_text(checked)}",
        {"situacao": "criada", "cena": _scene_data(scene), "fonte": _item_data(item), "tela": screen_data(screen),
         "avisos": checked.warnings if checked else []}, scene)


async def rewrite(services: Services, screen: Screen, *, checked: Checked | None = None, note: str = "", by: str = "",
                  scene_ref: str = "", place: Place | None = None, **options: Any) -> Result:
    """Muda o conteúdo ou as opções de uma tela que existe. Cada HTML novo vira uma versão, e dá para voltar."""
    obs = services.obs
    async with services.building, Undo() as undo:
        state = await obs.fresh()
        scene = resolver.find_scene(state, scene_ref) if scene_ref else None
        before = {key: getattr(screen, key) for key in (*options, "url", "version")}
        undo.add(lambda: asyncio.to_thread(service.update, screen.id, **before))
        changed = service.update(screen.id, **options) if options else screen
        if checked:
            changed = service.save_version(screen.id, checked.html, by=by, note=note)
            undo.add(lambda: asyncio.to_thread(service.drop_version, screen.id, changed.version, before["version"]))
        source, item = state.source_by_uuid(changed.source_uuid), None
        if source is None and scene:  # saiu do OBS: volta na cena pedida
            _taken(state, changed.name)
            item = await new_source(services, changed, scene, place or Place(), undo)
        elif source:
            settings = _browser(changed)
            now = (await obs.call("GetInputSettings", inputUuid=source.uuid))["inputSettings"]
            if any(now.get(key) != value for key, value in settings.items()):
                await obs.call("SetInputSettings", inputUuid=source.uuid, inputSettings=settings, overlay=True)
                undo.add(lambda: obs.call("SetInputSettings", inputUuid=source.uuid, inputSettings=now, overlay=False))
                await _hush(obs, changed)
            if scene and place:
                item, _created = await put(services, scene, source.uuid, place, undo)
            if checked and not (await obs.call("GetSourceActive", sourceUuid=source.uuid))["videoActive"]:
                await refresh_page(obs, source.uuid)  # no ar, a página mesma se troca, com uma passagem suave
        if scene:
            await _finish(services, scene)
    places = [found for found, _item in await scenes_with(obs, changed.source_uuid)] if changed.source_uuid else []
    where = f"nas cenas {', '.join(repr(s.name) for s in places)}" if len(places) > 1 else \
        f"na cena '{places[0].name}'" if places else "fora do OBS"
    version = f" Versão {changed.version} (a anterior, {before['version']}, volta com restaurar_tela)." \
        if checked and before["version"] else ""
    return Result(
        f"Tela '{changed.name}' atualizada, {where}.{version}"
        f"{await _window_text(obs, changed, checked, scene or places[0]) if places else ''}{_warn_text(checked)}",
        {"situacao": "atualizada", "tela": screen_data(changed), "cenas": [s.name for s in places],
         **({"fonte": _item_data(item)} if item else {}), "avisos": checked.warnings if checked else []},
        scene or next(iter(places), None))


def new_content(screen: Screen, html: str, changes: list[Change] | None) -> Checked | None:
    """O HTML que a mudança vai deixar, já conferido. None: o HTML não muda."""
    if html and changes:
        raise ScreenError("Mande o HTML inteiro ou as trocas de trecho, não os dois.")
    if screen.url and changes:
        raise ScreenError(f"A tela '{screen.name}' mostra uma página de fora: não há HTML para trocar um trecho.")
    if changes:
        html = service.edited(service.html_of(screen), changes)
    return service.check(html) if html else None


async def edit(services: Services, screen: Screen, *, html: str = "", changes: list[Change] | None = None, note: str = "",
               by: str = "", **options: Any) -> Result:
    checked = new_content(screen, html, changes)
    if checked is None and not options:
        raise ScreenError("Diga o que mudar na tela.")
    return await rewrite(services, screen, checked=checked, note=note, by=by, **options)


def old_version(screen: Screen, number: int | None) -> int:
    """A versão pedida ou, sem dizer qual, a anterior. Precisa estar guardada."""
    number = number or next((version.number for version in service.versions(screen.id) if version.number < screen.version), 0)
    if not number:
        raise ScreenError(f"A tela '{screen.name}' só tem uma versão.")
    service.html_of(screen, number)
    return number


async def restore(services: Services, screen: Screen, number: int | None, *, by: str = "") -> Result:
    """Volta a uma versão guardada (ver `old_version`). A volta também é uma versão: dá para desfazer."""
    number = old_version(screen, number)
    checked = service.check(service.html_of(screen, number))
    return await rewrite(services, screen, checked=checked, note=f"volta à versão {number}", by=by)


async def remove_screen(services: Services, screen: Screen) -> str:
    async with services.building:
        state = await services.obs.fresh()
        if source := state.source_by_uuid(screen.source_uuid):
            await delete_source(services.obs, source)
        service.remove(screen.id)
        services.screens.lives.pop(screen.id, None)
        await services.obs.refresh()
    return f"Tela '{screen.name}' apagada, com as versões dela."


def screen_data(screen: Screen) -> dict[str, Any]:
    program = programs.get(screen.program_id) if screen.program_id else None
    return {"id": screen.id, "nome": screen.name, "versao": screen.version or None, "url": screen.url or None,
            "tamanho": f"{screen.width}x{screen.height}", "fps": screen.fps, "transparente": screen.transparent,
            "som": screen.sound, "recomeca_ao_aparecer": screen.restart, "textos": screen.texts,
            "programa": program.name if program else None}


async def _window_text(obs: ObsService, screen: Screen, checked: Checked | None, scene: Scene) -> str:
    """O próximo passo, quando a tela tem um lugar reservado para a câmera e ele ainda está vazio."""
    if not checked or not checked.windows:
        return ""
    x, y, width, height = checked.windows[0]
    for item in map(_item_data, await read_items(obs, scene.uuid)):
        box = (item["x"], item["y"], item["largura"], item["altura"])
        if item["id"] != screen.source_uuid and all(abs(a - b) < 2 for a, b in zip(box, checked.windows[0], strict=True)):
            return ""
    return (f" Ela tem lugar para câmera em {x},{y} ({width}x{height}): ponha com obs_live_adicionar_fonte_existente, cena "
            f"'{scene.name}', posicao_x={x}, posicao_y={y}, largura={width}, altura={height}, ajuste=preencher e ordem_camada=0.")


def _warn_text(checked: Checked | None) -> str:
    return "".join(f"\nATENÇÃO: {warning}" for warning in checked.warnings) if checked else ""


# --------------------------------------------------------------- modelo pronto
async def from_model(services: Services, scene_name: str, name: str, html: str, *, camera: str = "", by: str = "",
                     **options: Any) -> Result:
    """Monta uma cena inteira de uma vez: a cena, a tela, a câmera na moldura e o som da rádio."""
    obs, checked = services.obs, service.check(html)
    scene_name, name = clean_name(scene_name, "cena"), clean_name(name, "tela")
    async with services.building, Undo() as undo:
        state = await obs.fresh()
        _taken(state, name)
        chosen = await _camera(services, state, camera) if checked.windows else None
        existing = _same_name(state, scene_name)
        if isinstance(existing, Source):
            raise ObsError(f"Já existe no OBS uma fonte chamada '{existing.name}': escolha outro nome para a cena.")
        scene = existing or await _new_scene(services, scene_name, undo)
        screen = service.create(name, html=checked.html, by=by, **options)
        undo.add(lambda: asyncio.to_thread(service.remove, screen.id))
        item = await new_source(services, screen, scene, Place(), undo)
        if chosen:
            x, y, width, height = checked.windows[0]
            await put(services, scene, chosen.uuid, Place(x, y, width, height, "preencher", layer=0, visible=True), undo)
        await _finish(services, scene)
    filled = f" Na moldura está '{chosen.name}'." if chosen else \
        " A moldura da câmera está vazia: não achei nenhuma câmera no OBS." if checked.windows else ""
    return Result(f"Cena '{scene.name}' {'recebeu' if existing else 'criada com'} a tela '{screen.name}', fora do ar.{filled}",
                  {"situacao": "criada", "cena": _scene_data(scene), "fonte": _item_data(item), "tela": screen_data(screen),
                   "camera": chosen.name if chosen else None}, scene)


async def _camera(services: Services, state: ObsState, ref: str) -> Source | None:
    """A imagem que vai na moldura: a pedida ou a da câmera padrão."""
    if ref:
        thing = find_thing(state, ref)
        if isinstance(thing, Source):
            return thing
    else:
        thing = resolver.default_camera(state, settings_store.roles())
        if thing is None:
            return None
    uuid, _name = await scenes.camera_source(services.obs, thing, dark=True)
    if source := state.source_by_uuid(uuid):
        return source
    if ref:
        raise ObsError(f"Não achei imagem de câmera na cena '{thing.name}'. Diga o nome da fonte (veja listar_fontes).")
    return None


async def follow_programs(services: Services, touched: set[str]) -> list[str]:
    """A tela que é de um programa só mostra sempre os dados dele, até na foto de antes da hora. A do programa padrão, ou de
    mais de um, mostra os de quem estiver no ar. `touched`: cenas (uuid) que mudaram de dono. Devolve o que mudou."""
    state, changed = await services.obs.fresh(), []
    for screen in service.list_screens():
        places = [scene for scene, _item in await scenes_with(services.obs, screen.source_uuid)] if screen.source_uuid else []
        if not touched.intersection(scene.uuid for scene in places):
            continue
        owners = {p.id: p for p in programs.active_programs() if programs.scene_of(state, p) in places}
        only = next(iter(owners.values())) if len(owners) == 1 else None
        wanted = only.id if only and not only.is_default else None
        if screen.program_id != wanted:
            service.update(screen.id, program_id=wanted)
            changed.append(f"A tela '{screen.name}' agora mostra os dados " +
                           (f"de '{only.name}', mesmo fora do horário dele." if wanted else "do programa que estiver no ar."))
    return changed


# ------------------------------------------------------------- imagem e vídeo
async def add_art(services: Services, scene_ref: str, art_id: int, name: str, place: Place, *, loop: bool = True,
                  with_sound: bool = False) -> Result:
    """Põe numa cena uma imagem ou um vídeo da biblioteca, com uma cópia própria do arquivo."""
    obs, art = services.obs, arts.get_art(art_id)
    name = clean_name(name or art.name, "fonte")
    async with services.building, Undo() as undo:
        state = await obs.fresh()
        scene = resolver.find_scene(state, scene_ref)
        if other := _same_name(state, name):
            raise ObsError(f"Já existe no OBS '{other.name}': escolha outro nome para a fonte.")
        source, folder = arts.art_file(art), services.settings.media_dir / "fontes"
        copy = folder / f"{now_local():%Y%m%d_%H%M%S_%f}{source.suffix}"
        undo.add(lambda: asyncio.to_thread(copy.unlink, missing_ok=True))
        await asyncio.to_thread(_copy, source, copy)
        video = art.kind == "video"
        settings = {"is_local_file": True, "local_file": copy.as_posix(), "looping": loop, "restart_on_activate": True,
                    "close_when_inactive": True} if video else {"file": copy.as_posix(), "unload": False}
        made = await obs.call("CreateInput", sceneUuid=scene.uuid, inputName=name, sceneItemEnabled=False,
                              inputKind="ffmpeg_source" if video else "image_source", inputSettings=settings)
        added = Source(made["inputUuid"], name, "ffmpeg_source" if video else "image_source", has_audio=video)
        undo.add(lambda: delete_source(obs, added))
        if video and not with_sound:
            await obs.call("SetInputMute", inputUuid=added.uuid, inputMuted=True)
        await obs.fresh()
        item, _created = await put(services, scene, added.uuid, place, undo, fresh=True)
        await _finish(services, scene)
    quiet = " O som dele está desligado." if video and not with_sound else ""
    return Result(f"{'Vídeo' if video else 'Imagem'} '{name}' na cena '{scene.name}'.{_place_text(item)}{quiet}",
                  {"situacao": "criada", "cena": _scene_data(scene), "fonte": _item_data(item)}, scene)


def _copy(source: Path, copy: Path) -> None:
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, copy)


# --------------------------------------------------- câmera, microfone e outros aparelhos
async def for_device(services: Services, name: str, kind: str, value: str) -> tuple[Source | None, bool]:
    """A fonte com esse nome, se ela existe, e se já usa este aparelho. Recusa o que daria errado depois."""
    obs, what = services.obs, devices.KINDS[kind]
    state = await obs.fresh()
    thing = _same_name(state, clean_name(name, "fonte"))
    if thing and not (isinstance(thing, Source) and await devices.same_kind(obs, thing, kind)):
        raise ObsError(f"Já existe no OBS '{thing.name}', que não é {what.label}: escolha outro nome.")
    user = await devices.using(obs, kind, value)
    if user and user != thing:
        if user.name in state.global_audio:
            raise ObsError(f"Esse som já está no OBS: é '{user.name}', que toca em todas as cenas.")
        raise ObsError(f"Esse aparelho já está no OBS: é a fonte '{user.name}'. Para usar a mesma em outra cena, chame "
                       "obs_live_adicionar_fonte_existente.")
    return thing, user is not None


async def add_device(services: Services, scene_ref: str, name: str, kind: str, value: str, place: Place, *,
                     with_sound: bool = False, even_dark: bool = False, options: dict[str, Any] | None = None) -> Result:
    """Põe numa cena uma câmera, um microfone, uma tela... Se já há uma fonte dessas com este nome, ela troca de aparelho.
    Sem imagem, desfaz tudo e diz o que conferir, a não ser com `even_dark`."""
    obs, what, name = services.obs, devices.KINDS[kind], clean_name(name, "fonte")
    settings, size = devices.settings(kind, value) | (options or {}), (0.0, 0.0)
    async with services.building, Undo() as undo:
        source, same = await for_device(services, name, kind, value)
        scene, new = resolver.find_scene(obs.state, scene_ref), source is None
        if source is None:
            made = await obs.call("CreateInput", sceneUuid=scene.uuid, inputName=name, inputKind=what.obs,
                                  inputSettings=settings, sceneItemEnabled=False)
            created = Source(made["inputUuid"], name, what.obs)
            undo.add(lambda: delete_source(obs, created))
            source = (await obs.fresh()).source_by_uuid(created.uuid) or created
            if source.has_audio:
                await obs.call("SetInputMute", inputUuid=source.uuid, inputMuted=not with_sound)
        elif not same or options:
            if kind == devices.ADDRESS and not even_dark:  # prova antes: um endereço errado apagaria a que está funcionando
                async with devices.probe(obs, what, settings) as hidden:
                    _need_image(await _first_image(obs, hidden), name, kind)
            before = (await obs.call("GetInputSettings", inputUuid=source.uuid))["inputSettings"]
            undo.add(lambda: obs.call("SetInputSettings", inputUuid=source.uuid, inputSettings=before, overlay=False))
            await obs.call("SetInputSettings", inputUuid=source.uuid, inputSettings=settings, overlay=True)
            await asyncio.sleep(CHANGED_S)
        if what.image and what.hidden:  # do que só funciona enquanto aparece, quem confere a imagem é a foto
            size = await _first_image(obs, source)
            if not even_dark:
                _need_image(size, name, kind)
        item, _created = await put(services, scene, source.uuid, place, undo, fresh=new)
        await _finish(services, scene)
    done = "criada" if new else "ja_existia" if same else "trocada"
    said = {"criada": "criada", "ja_existia": "já existia e está", "trocada": "trocou de aparelho e está"}[done]
    text = f"Fonte '{source.name}' ({what.label}) {said} na cena '{scene.name}'."
    if what.image:
        text += _place_text(item) + (f" A imagem chega em {size[0]:g}x{size[1]:g}." if size[0] else "")
    if new and what.image and source.has_audio:
        text += f" O som dela está {'ligado' if with_sound else 'desligado'}."
    if new and with_sound and (other := await devices.maybe_doubled(obs, kind, value)):
        text += f"\nATENÇÃO: '{other}' talvez já capte este mesmo som. Confira se ele não ficou dobrado."
    return Result(text, {"situacao": done, "cena": _scene_data(scene), "fonte": _item_data(item)}, scene)


def _need_image(size: tuple[float, float], name: str, kind: str) -> None:
    if not size[0]:
        raise ObsError(f"Não chegou imagem de '{name}', então nada foi mudado no OBS. {devices.KINDS[kind].check} Para deixar "
                       "pronto mesmo assim, chame de novo com mesmo_sem_imagem=true.")


async def _first_image(obs: ObsService, source: Source) -> tuple[float, float]:
    """Tamanho da imagem, assim que ela chega. Zero: não chegou a tempo."""
    clock = asyncio.get_running_loop().time
    deadline = clock() + FIRST_IMAGE_S
    scene, item = (await scenes_with(obs, source.uuid))[0]
    while True:
        now = (await obs.call("GetSceneItemTransform", sceneUuid=scene.uuid, sceneItemId=item.id))["sceneItemTransform"]
        if now["sourceWidth"] or clock() >= deadline:
            return now["sourceWidth"], now["sourceHeight"]
        await asyncio.sleep(0.2)


# ------------------------------------------------------------------------- foto
async def picture(services: Services, scene: Scene | None) -> tuple[bytes | None, str]:
    """A foto para mostrar junto da resposta. Se não der, diz por quê: a operação já foi feita e não se perde por isso."""
    if scene is None:
        return None, ""
    try:
        return await photo.of_scene(services, scene)
    except ObsError as exc:
        return None, f"Sem foto: {exc}"
