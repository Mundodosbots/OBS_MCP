"""Deixa pronta a cena que vai ao ar: notícia ou patrocinador. Nada aqui muda o que está no ar."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

from app import settings_store
from app.db.models import Sponsor
from app.db.session import db_session
from app.news.collector import PreparedNews
from app.obs import layouts, media, resolver, scenes, sound
from app.obs.items import enable_item
from app.obs.service import ObsService
from app.obs.state import Scene, Source
from app.programs import service as programs

VIDEO_KINDS = {"ffmpeg_source", "vlc_source"}


class MaterialError(Exception):
    """O material deste patrocinador não pode ir ao ar. Os outros podem."""


@dataclass(frozen=True)
class Material:
    """Uma inserção pronta para entrar."""

    scene: Scene
    seconds: float  # tempo no ar; com `video`, é o limite
    video: str = ""  # uuid da fonte de vídeo que decide a hora de voltar
    mute: list[str] = field(default_factory=list)  # fontes do operador que ficam mudas só durante a exibição


def _system_scene(obs: ObsService, role: str) -> Scene:
    scene = resolver.system_scene(obs.state, settings_store.roles(), role)
    if scene is None:
        raise scenes.NotPrepared(f"a cena '{getattr(settings_store.roles(), role).nome}' não está no OBS: use 'Preparar cenas'")
    return scene


async def news(obs: ObsService, camera: Scene, prepared: PreparedNews) -> Material:
    cfg, scene, layout = settings_store.automation(), _system_scene(obs, "noticia"), layouts.get("noticia")
    shown = await _in_the_window(obs, camera)
    await scenes.set_art(obs, scene, layout.url(
        {"titulo": prepared.title, "imagem": prepared.image_path, "chamada": cfg.noticia_chamada,
         "sem_camera": "" if shown else "1"}))
    box = layout.window_box(obs.state.canvas)
    window = await scenes.window_changes(obs, scene, shown, box) if box else {}
    await sound.carry(obs, await sound.audible(obs, camera.uuid), scene.uuid, window)
    return Material(scene, cfg.noticia_duracao_s)


async def _in_the_window(obs: ObsService, base: Scene) -> Scene | None:
    """A cena cuja imagem vai na janelinha: a que está no ar ou, se ela é uma tela de programa sem câmera, a câmera padrão."""
    state, roles = obs.state, settings_store.roles()
    if base not in resolver.cameras(state, roles) and (await scenes.camera_source(obs, base))[0] == base.uuid:
        base = resolver.default_camera(state, roles)
    return base if base and await scenes.has_picture(obs, base) else None


async def sponsor(obs: ObsService, camera: Scene, item: Sponsor) -> Material:
    if item.material_type == "cena":
        return await _operator_scene(obs, camera, item)
    if item.material_type == "card":
        material = await _card(obs, item)
    else:
        material = await _file(obs, item)
    await sound.carry(obs, await sound.audible(obs, camera.uuid), material.scene.uuid)
    return material


def _seconds(item: Sponsor) -> float:
    return item.duration_s or settings_store.automation().patrocinador_imagem_duracao_s


async def _card(obs: ObsService, item: Sponsor) -> Material:
    scene = _system_scene(obs, "card")
    logo = item.logo_path if item.logo_path and Path(item.logo_path).is_file() else ""
    await scenes.set_art(obs, scene, layouts.get("patrocinio_card").url(
        {"nome": item.name, "frase": item.phrase, "telefone": item.phone, "instagram": item.instagram, "logo": logo}))
    return Material(scene, _seconds(item))


async def _file(obs: ObsService, item: Sponsor) -> Material:
    cfg, scene, path = settings_store.automation(), _system_scene(obs, "patrocinio"), Path(item.file_path)
    if not item.file_path:
        raise MaterialError("ainda não tem material: falta mandar a imagem ou o vídeo")
    if not path.is_file():
        raise MaterialError("o arquivo sumiu do disco: envie de novo")
    image, video = await scenes.require_part(obs, scene, scenes.IMAGE), await scenes.require_part(obs, scene, scenes.VIDEO)
    is_video = item.file_kind == "video"
    if is_video:
        try:
            await media.load(obs, video.uuid, path)
        except media.BadVideo as exc:
            raise MaterialError(str(exc)) from exc
        await obs.call("SetInputMute", inputUuid=video.uuid, inputMuted=cfg.patrocinador_sem_som)
    else:
        _check_image(path)
        await obs.call("SetInputSettings", inputUuid=image.uuid, inputSettings={"file": str(path)}, overlay=True)
    await enable_item(obs, scene.uuid, video.id, is_video)
    await enable_item(obs, scene.uuid, image.id, not is_video)
    return Material(scene, cfg.patrocinador_video_max_s, video.uuid) if is_video else Material(scene, _seconds(item))


def _check_image(path: Path) -> None:
    try:
        with Image.open(path) as image:
            image.verify()
    except Exception as exc:  # noqa: BLE001 - o Pillow levanta de tudo com arquivo estragado
        raise MaterialError(f"a imagem {path.name} está com defeito: envie de novo") from exc


# ------------------------------------------------------- cena do operador
def sponsor_scene(obs: ObsService, item: Sponsor) -> Scene:
    """Cena do OBS que é o material do patrocinador. Se ela foi renomeada ou refeita, atualiza o cadastro."""
    state = obs.state
    scene = state.scene_by_uuid(item.scene_uuid) or state.scene_by_name(item.scene_name)
    if scene is None:
        raise MaterialError(f"a cena '{item.scene_name}' não existe no OBS")
    if resolver.role_of(state, settings_store.roles(), scene) or scene in programs.base_scenes(state):
        raise MaterialError(f"a cena '{scene.name}' é uma câmera, a tela de um programa ou uma cena do sistema: escolha outra")
    if (item.scene_uuid, item.scene_name) != (scene.uuid, scene.name):
        with db_session() as session:
            if row := session.get(Sponsor, item.id):
                row.scene_uuid, row.scene_name = scene.uuid, scene.name
    return scene


async def ready_scene(obs: ObsService, camera: Scene, item: Sponsor) -> Scene:
    """A cena do patrocinador, se puder ir ao ar: sem o som da rádio, não vai."""
    scene = sponsor_scene(obs, item)
    if missing := await sound.missing(obs, camera.uuid, scene.uuid):
        names = ", ".join(source.name for source in missing)
        raise MaterialError(f"a cena '{scene.name}' está sem o som da rádio ({names}): use 'Levar o som da rádio para a cena'")
    return scene


async def _operator_scene(obs: ObsService, camera: Scene, item: Sponsor) -> Material:
    """A cena é do operador: não se mexe nela."""
    scene = await ready_scene(obs, camera, item)
    own = await _own_sources(obs, camera, scene)
    muted: list[str] = []
    if settings_store.automation().patrocinador_sem_som:
        for source in own:
            if not (await obs.call("GetInputMute", inputUuid=source.uuid))["inputMuted"]:
                muted.append(source.uuid)
    if item.duration_s is None:
        for source in own:
            if source.kind in VIDEO_KINDS and not await _loops(obs, source):
                return Material(scene, settings_store.automation().patrocinador_video_max_s, source.uuid, muted)
    return Material(scene, _seconds(item), mute=muted)


async def _own_sources(obs: ObsService, camera: Scene, scene: Scene) -> list[Source]:
    """Fontes com som que são do patrocinador, e não o som da rádio."""
    radio = await sound.audible(obs, camera.uuid)
    return [source for uuid, source in (await sound.audible(obs, scene.uuid)).items() if uuid not in radio]


async def _loops(obs: ObsService, source: Source) -> bool:
    settings = (await obs.call("GetInputSettings", inputUuid=source.uuid))["inputSettings"]
    return bool(settings.get("looping") or settings.get("loop", source.kind == "vlc_source"))
