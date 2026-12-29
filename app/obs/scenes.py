"""Cenas que o sistema cria no OBS: notícia, patrocinador, card e GC. Nunca altera as do operador sem ser pedido."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app import settings_store
from app.obs import layouts, resolver
from app.obs.client import ObsError
from app.obs.items import Item, add_item, enable_item, fit, read_items, shown_sources
from app.obs.service import ObsService
from app.obs.state import ObsState, Scene
from app.settings_store import ObsRef

GROUND_COLOR = 0xFF2D0E1C  # roxo do fundo das artes (#1c0e2d), na ordem do OBS: alfa, azul, verde, vermelho
HIDES_GC = 0.5  # uma imagem deste tamanho (parte da tela) por cima do GC o esconde
# Fontes que nunca são a imagem de uma câmera
_NOT_A_CAMERA = {"color_source", "image_source", "slideshow", "text_gdiplus", "text_ft2_source", "browser_source"}


class NotPrepared(ObsError):
    """Falta no OBS uma cena ou fonte do sistema. 'Preparar cenas' resolve."""


@dataclass(frozen=True)
class Part:
    """Fonte que o sistema cria dentro de uma cena dele. O final do nome diz o que ela é, mesmo se a cena for renomeada."""

    suffix: str
    kind: str
    settings: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True

    def name_in(self, scene: str) -> str:
        return f"{scene} ({self.suffix})"


GROUND = Part("fundo", "color_source_v3", {"color": GROUND_COLOR, "width": layouts.SIZE[0], "height": layouts.SIZE[1]})
PAGE = {"is_local_file": False, "width": layouts.SIZE[0], "height": layouts.SIZE[1], "css": "", "restart_when_active": False}
# A página da arte só existe enquanto aparece: assim nenhum quadro da anterior vaza na entrada.
ART = Part("arte", "browser_source", {**PAGE, "shutdown": True})
# O GC fica aberto o tempo todo: o letreiro não pode recomeçar a cada corte. Quem mantém o endereço certo é o app/obs/gc.py.
GC_PAGE = Part("página", "browser_source", {**PAGE, "shutdown": False})
IMAGE = Part("imagem", "image_source", {"unload": False}, enabled=False)
VIDEO = Part("vídeo", "ffmpeg_source", {
    "is_local_file": True, "looping": False, "restart_on_activate": True, "close_when_inactive": True,
    "clear_on_media_end": True,  # sem isto, o último quadro do vídeo anterior pisca na entrada do próximo
}, enabled=False)

# Papel → fontes, de baixo para cima. O GC é criado antes porque entra por cima das outras.
RECIPES: dict[str, tuple[Part, ...]] = {
    "gc": (GC_PAGE,),
    "noticia": (GROUND, ART),
    "patrocinio": (GROUND, IMAGE, VIDEO),
    "card": (GROUND, ART),
}


def part_of(items: list[Item], part: Part) -> Item | None:
    return next((i for i in items if i.name.endswith(f"({part.suffix})") and not i.is_scene), None)


async def require_part(obs: ObsService, scene: Scene, part: Part) -> Item:
    item = part_of(await read_items(obs, scene.uuid), part)
    if item is None:
        raise NotPrepared(f"a cena '{scene.name}' está sem a fonte '{part.suffix}': use 'Preparar cenas'")
    return item


# --------------------------------------------------------------- preparação
async def incomplete(obs: ObsService) -> bool:
    """Falta no OBS alguma cena do sistema, ou alguma fonte dentro delas?"""
    state, roles = obs.state, settings_store.roles()
    for role, parts in RECIPES.items():
        scene = resolver.system_scene(state, roles, role)
        items = await read_items(obs, scene.uuid) if scene else []
        if scene is None or any(part_of(items, part) is None for part in parts):
            return True
    return False


async def prepare(obs: ObsService) -> list[str]:
    """Cria no OBS o que faltar das cenas do sistema. Pode repetir à vontade. Devolve o que foi feito."""
    done: list[str] = []
    for role, parts in RECIPES.items():
        state, roles = await obs.fresh(), settings_store.roles()
        scene = resolver.system_scene(state, roles, role)
        created = scene is None
        if scene is None:
            scene = await _create_scene(obs, state, getattr(roles, role).nome)
        ref: ObsRef = getattr(roles, role)
        if (ref.uuid, ref.nome) != (scene.uuid, scene.name):
            ref.uuid, ref.nome = scene.uuid, scene.name
            settings_store.save(settings_store.KEY_ROLES, roles, changed={role})
        fixed = [part.suffix for part in await ensure_parts(obs, scene, parts)]
        if role != "gc" and await put_gc(obs, scene):
            fixed.append("GC")
        if created:
            done.append(f"cena '{scene.name}' criada")
        elif fixed:
            done.append(f"cena '{scene.name}' consertada ({', '.join(fixed)})")
    return done


async def _create_scene(obs: ObsService, state: ObsState, wanted: str) -> Scene:
    taken = {s.name for s in state.scenes} | {s.name for s in state.sources}
    name = next((n for n in resolver.names_for(wanted) if n not in taken), None)
    if name is None:
        raise ObsError(f"O OBS já tem outras cenas chamadas '{wanted}'. Renomeie-as e tente de novo.")
    return Scene((await obs.call("CreateScene", sceneName=name))["sceneUuid"], name)


async def ensure_parts(obs: ObsService, scene: Scene, parts: tuple[Part, ...]) -> list[Part]:
    """Garante as fontes da cena, cada uma no seu lugar. Devolve as que faltavam."""
    canvas = obs.state.canvas
    items = await read_items(obs, scene.uuid)
    created, below = [], 0
    for part in parts:
        item = part_of(items, part)
        if item is not None:
            below = item.index + 1
            continue
        name = part.name_in(scene.name)
        existing = (await obs.fresh()).source_by_name(name)
        if existing is None:
            made = await obs.call("CreateInput", sceneUuid=scene.uuid, inputName=name, inputKind=part.kind,
                                  inputSettings=part.settings, sceneItemEnabled=False)
            where = {"sceneUuid": scene.uuid, "sceneItemId": made["sceneItemId"]}
            steps = [("SetSceneItemTransform", {**where, "sceneItemTransform": fit(0, 0, *canvas)}),
                     ("SetSceneItemIndex", {**where, "sceneItemIndex": below}),
                     ("SetSceneItemEnabled", {**where, "sceneItemEnabled": part.enabled})]
            if part is VIDEO:
                steps.insert(0, ("SetInputMute", {"inputUuid": made["inputUuid"], "inputMuted": True}))
            for reply in await obs.batch(*steps):
                reply.get()
        else:  # a fonte ficou no OBS, mas foi tirada da cena
            item_id = await add_item(obs, scene.uuid, existing.uuid, fit(0, 0, *canvas), index=below)
            if not part.enabled:
                await enable_item(obs, scene.uuid, item_id, False)
        created.append(part)
        below += 1
    return created


async def put_gc(obs: ObsService, scene: Scene) -> bool:
    """Põe o GC por cima da cena. Devolve False se ele já estava lá."""
    gc = resolver.system_scene(await obs.fresh(), settings_store.roles(), "gc")
    if gc is None:
        raise ObsError("A cena do GC ainda não existe: use 'Preparar cenas'.")
    if gc == scene:
        raise ObsError("O GC não pode entrar dentro dele mesmo.")
    item = next((i for i in await read_items(obs, scene.uuid) if i.uuid == gc.uuid), None)
    if item is None:
        await add_item(obs, scene.uuid, gc.uuid, fit(0, 0, *obs.state.canvas))
        return True
    if not item.enabled:
        await enable_item(obs, scene.uuid, item.id, True)
        return True
    return False


def cover_over_gc(items: list[Item], gc: Scene, canvas: tuple[int, int]) -> float | None:
    """Quanto da tela (0 a 1) está ocupado por algo por cima do GC. None: ele não está ligado, em tela cheia, na cena."""
    shown = [item for item in items if item.enabled and not item.off_screen]
    place = next((n for n, item in enumerate(shown) if item.uuid == gc.uuid), None)
    if place is None or shown[place].visible_area(canvas) < 0.99:
        return None
    return max((item.visible_area(canvas) for item in shown[place + 1:]), default=0.0)


async def raise_gc(obs: ObsService, scene: Scene) -> bool:
    """O OBS põe cada fonte nova por cima de tudo: uma câmera colocada depois do GC o esconde. Traz ele de volta para cima.
    Um logotipo pequeno por cima do GC fica onde está. Diz se precisou."""
    gc = resolver.system_scene(obs.state, settings_store.roles(), "gc")
    items = await read_items(obs, scene.uuid)
    if gc is None or (cover_over_gc(items, gc, obs.state.canvas) or 0) < HIDES_GC:
        return False
    item = next(i for i in items if i.uuid == gc.uuid and i.enabled)
    await obs.call("SetSceneItemIndex", sceneUuid=scene.uuid, sceneItemId=item.id, sceneItemIndex=len(items) - 1)
    return True


# --------------------------------------------------------------- conteúdo
async def set_art(obs: ObsService, scene: Scene, url: str) -> None:
    art = await require_part(obs, scene, ART)
    await obs.call("SetInputSettings", inputUuid=art.uuid, inputSettings={"url": url}, overlay=True)


async def camera_source(obs: ObsService, camera: Scene, *, dark: bool = False) -> tuple[str, str]:
    """uuid e nome do que aparece na janelinha: a imagem da câmera, sem o GC. Sem achar, a cena inteira. `dark`: serve também
    a câmera de que ainda não veio imagem, porque está desligada ou porque é NDI, que só recebe enquanto aparece."""
    role = resolver.camera_role(obs.state, settings_store.roles(), camera)
    chosen = resolver.source_of(obs.state, role.janela) if role else None
    if chosen is None:
        options = [s for s in await shown_sources(obs, camera.uuid, off_screen=False) if s.source.has_video
                   and s.source.kind not in _NOT_A_CAMERA and (s.area > 0 or (dark and not s.image))]
        chosen = max(options, key=lambda s: s.area).source if options else camera
    return chosen.uuid, chosen.name


async def has_picture(obs: ObsService, camera: Scene) -> bool:
    """Há alguma imagem na cena, além do GC? Numa câmera ainda por ligar, a janelinha mostraria só o letreiro em miniatura."""
    role = resolver.camera_role(obs.state, settings_store.roles(), camera)
    if role and resolver.source_of(obs.state, role.janela):
        return True
    gc = resolver.system_scene(obs.state, settings_store.roles(), "gc")
    return any(item.enabled and not item.off_screen and (gc is None or item.uuid != gc.uuid)
               and item.visible_area(obs.state.canvas) > 0 for item in await read_items(obs, camera.uuid))


async def is_layout(obs: ObsService, scene: Scene) -> bool:
    """A cena foi feita com um layout (ou ficou pela metade, só com coisas nossas)? Uma do operador nunca é coberta."""
    items = await read_items(obs, scene.uuid)
    return part_of(items, ART) is not None or not [item for item in items if part_of([item], GROUND) is None]


async def window_changes(obs: ObsService, scene: Scene, camera: Scene | None,
                         box: tuple[float, float, float, float]) -> dict[int, bool]:
    """Itens a ligar e desligar na cena para a janelinha da arte mostrar esta câmera e nenhuma outra (None: nenhuma). Se o
    operador ajustou o tamanho dela à mão, respeita."""
    uuid = (await camera_source(obs, camera))[0] if camera else ""
    roles = settings_store.roles()
    others = {(await camera_source(obs, other))[0] for other in resolver.cameras(obs.state, roles)} - {uuid}
    items = await read_items(obs, scene.uuid)
    art = part_of(items, ART)
    current, changes = None, {}
    for item in items:
        if item.off_screen or item is art:
            continue
        at_window = abs(item.transform["positionX"] - box[0]) < 2 and abs(item.transform["positionY"] - box[1]) < 2
        if item.uuid == uuid and current is None:
            current = item
        elif item.enabled and (item.uuid in others or at_window):
            changes[item.id] = False
    if not uuid:
        return changes
    if current is None:
        changes[await add_item(obs, scene.uuid, uuid, fit(*box, fill=True), index=art.index + 1 if art else None,
                               enabled=False)] = True
    elif not current.enabled:
        changes[current.id] = True
    return changes
