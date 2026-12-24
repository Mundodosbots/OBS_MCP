"""Liga nomes e papéis guardados às cenas e fontes que existem agora no OBS."""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from typing import Protocol, TypeVar

from app import settings_store
from app.obs.client import ObsError
from app.obs.state import ObsState, Scene, Source
from app.settings_store import CameraRole, ObsRef, RolesConfig


class Named(Protocol):
    @property
    def uuid(self) -> str: ...
    @property
    def name(self) -> str: ...


T = TypeVar("T", bound=Named)

# Papéis das cenas que o sistema cria e, de cada uma, o final do nome de uma fonte que só ele cria dentro dela.
SYSTEM_ROLES = {"noticia": "arte", "patrocinio": "vídeo", "card": "arte", "gc": "página"}


def fold(text: str) -> str:
    """Texto sem acentos nem maiúsculas, para comparar o que uma pessoa digitou."""
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(c for c in normalized if not unicodedata.combining(c)).casefold().strip()


def find(options: Sequence[T], ref: str, what: str) -> T:
    """Aceita uuid, nome exato, nome sem acentos/maiúsculas ou um pedaço que só exista em um."""
    text = ref.strip()
    if not text:
        raise ObsError(f"Diga qual {what}.")
    for match in (
        [o for o in options if o.uuid == text],
        [o for o in options if o.name == text],
        [o for o in options if fold(o.name) == fold(text)],
        [o for o in options if fold(text) in fold(o.name)],
    ):
        if len(match) == 1:
            return match[0]
        if match:
            names = ", ".join(f"'{o.name}'" for o in match[:8])
            raise ObsError(f"'{text}' serve para mais de uma {what}: {names}. Use o nome completo.")
    raise ObsError(f"Não existe {what} '{text}' no OBS.")


def find_scene(state: ObsState, ref: str) -> Scene:
    return find(state.scenes, ref, "cena")


def find_source(state: ObsState, ref: str) -> Source:
    return find(state.sources, ref, "fonte")


def scene_of(state: ObsState, ref: ObsRef) -> Scene | None:
    """Cena escolhida pelo usuário: pelo uuid ou, se ela foi refeita, pelo nome."""
    return state.scene_by_uuid(ref.uuid) or state.scene_by_name(ref.nome)


def source_of(state: ObsState, ref: ObsRef) -> Source | None:
    return state.source_by_uuid(ref.uuid) or state.source_by_name(ref.nome)


def names_for(wanted: str) -> list[str]:
    """Nomes que uma cena do sistema pode ter: o combinado ou, se o operador já usava esse nome, uma variação."""
    return [wanted, f"{wanted} (sistema)", f"{wanted} (sistema 2)"]


def system_scene(state: ObsState, roles: RolesConfig, role: str) -> Scene | None:
    """Cena do sistema para o papel. Uma cena do operador com o mesmo nome não serve: falta nela a nossa fonte."""
    ref: ObsRef = getattr(roles, role)
    if scene := state.scene_by_uuid(ref.uuid):
        return scene
    ours = (name for name in names_for(ref.nome) if state.source_by_name(f"{name} ({SYSTEM_ROLES[role]})"))
    return next((scene for name in ours if (scene := state.scene_by_name(name))), None)


def cameras(state: ObsState, roles: RolesConfig) -> list[Scene]:
    found = (scene_of(state, ref) for ref in roles.cameras)
    return list(dict.fromkeys(scene for scene in found if scene))


def default_camera(state: ObsState, roles: RolesConfig) -> Scene | None:
    """A câmera padrão escolhida; sem escolha, a primeira câmera da lista."""
    if roles.camera_padrao.nome:
        return scene_of(state, roles.camera_padrao)
    return next(iter(cameras(state, roles)), None)


def camera_role(state: ObsState, roles: RolesConfig, scene: Scene) -> CameraRole | None:
    return next((ref for ref in roles.cameras if scene_of(state, ref) == scene), None)


def role_of(state: ObsState, roles: RolesConfig, scene: Scene | None) -> str | None:
    """Papel da cena, para mostrar: noticia, patrocinio, card, gc ou camera."""
    if scene is None:
        return None
    for role in SYSTEM_ROLES:
        if system_scene(state, roles, role) == scene:
            return role
    return "camera" if scene in cameras(state, roles) else None


def system_scenes(state: ObsState, roles: RolesConfig) -> list[Scene]:
    """Cenas do sistema que cobrem a tela: só vão ao ar durante uma inserção."""
    return [s for s in (system_scene(state, roles, role) for role in ("noticia", "patrocinio", "card")) if s]


def sync_roles(state: ObsState) -> None:
    """Guarda uuid e nome atuais: a cena pode ter sido renomeada, ou refeita com o mesmo nome."""
    roles = settings_store.roles()
    before = roles.model_copy(deep=True)
    found = [(ref, scene_of(state, ref)) for ref in (*roles.cameras, roles.camera_padrao)]
    found += [(getattr(roles, role), system_scene(state, roles, role)) for role in SYSTEM_ROLES]
    for ref, scene in found:
        if scene:
            ref.uuid, ref.nome = scene.uuid, scene.name
    for camera in roles.cameras:
        if source := source_of(state, camera.janela):
            camera.janela.uuid, camera.janela.nome = source.uuid, source.name
    if roles != before:
        settings_store.save(settings_store.KEY_ROLES, roles, changed=())


def role_problems(state: ObsState, roles: RolesConfig) -> dict[str, str]:
    """O que falta para o modo automático funcionar, por papel (vazio = tudo certo)."""
    if not state.connected:
        return {"obs": state.error or "OBS desconectado"}
    problems: dict[str, str] = {}
    if not roles.cameras:
        problems["cameras"] = "nenhuma câmera escolhida: marque em Automação quais cenas são câmeras"
    elif not cameras(state, roles):
        problems["cameras"] = "nenhuma das câmeras escolhidas existe nesta coleção de cenas do OBS"
    if roles.camera_padrao.nome and scene_of(state, roles.camera_padrao) is None:
        problems["camera_padrao"] = f"a cena '{roles.camera_padrao.nome}' não existe no OBS"
    for role in SYSTEM_ROLES:
        if system_scene(state, roles, role) is None:
            problems[role] = f"a cena '{getattr(roles, role).nome}' ainda não está no OBS: use 'Preparar cenas'"
    return problems
