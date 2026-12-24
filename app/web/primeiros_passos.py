"""Lista "Primeiros passos" do Início: o que falta para a rádio poder ligar o modo automático e o que fazer em cada item."""

from __future__ import annotations

from dataclasses import dataclass, field

from app import control, settings_store
from app.obs import resolver
from app.obs.client import ObsError
from app.obs.items import read_items
from app.obs.scenes import RECIPES, part_of
from app.services import Services
from app.settings_store import KEY_SOUND_CHECK
from app.sponsors import service as sponsors

WAITING = "Conecte o OBS primeiro."


@dataclass(frozen=True)
class Action:
    """Botão que resolve o item: um formulário (`fields`) ou, com `link`, só o caminho para a tela certa. Só aparece para
    quem tem a permissão `needs`."""

    label: str
    url: str
    needs: str = "automacao_config"
    link: bool = False
    fields: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Step:
    title: str
    done: bool
    text: str
    actions: list[Action] = field(default_factory=list)


async def list_steps(services: Services) -> list[Step]:
    state = services.obs.state
    connected = Step("OBS conectado", state.connected, "Tudo certo." if state.connected else (
        f"{state.error} No OBS, em Ferramentas > Configurações do servidor WebSocket, marque 'Ativar servidor WebSocket'; "
        "a porta e a senha ficam no botão 'Mostrar informações de conexão'."),
        [] if state.connected else [Action("Ler do OBS deste PC", "/sistema/obs/deste-pc?de=inicio", "sistema"),
                                    Action("Digitar porta e senha", "/sistema", "sistema", link=True)])
    obs_steps = (_cameras, _scenes, _gc, _sound)
    titles = ("Câmeras escolhidas", "Cenas do sistema criadas no OBS", "GC em cima das câmeras", "Som da rádio")
    steps = [connected]
    for title, check in zip(titles, obs_steps, strict=True):
        try:
            done, text, actions = await check(services) if state.connected else (False, WAITING, [])
        except ObsError as exc:  # o OBS fechou, ou está trocando de coleção, bem agora
            done, text, actions = False, str(exc), []
        steps.append(Step(title, done, text, actions))
    active = sponsors.list_sponsors(active_only=True)
    steps.append(Step("Patrocinador cadastrado", bool(active),
                      f"{len(active)} no rodízio." if active else "Sem patrocinador, só as notícias entram.",
                      [] if active else [Action("Cadastrar", "/patrocinadores/novo", "patrocinadores", link=True)]))
    on = services.engine.display_state() != "DESLIGADO"
    steps.append(Step("Modo automático ligado", on, "Tudo certo." if on else "Quando o resto estiver pronto, use o botão LIGAR."))
    return steps


Result = tuple[bool, str, list[Action]]


async def _cameras(services: Services) -> Result:
    found = resolver.cameras(services.obs.state, settings_store.roles())
    if found:
        return True, f"{', '.join(scene.name for scene in found)}.", []
    return False, "Marque quais cenas do OBS são câmeras.", [Action("Escolher", "/automacao", link=True)]


async def _scenes(services: Services) -> Result:
    state, roles = services.obs.state, settings_store.roles()
    for role, parts in RECIPES.items():
        scene = resolver.system_scene(state, roles, role)
        items = await read_items(services.obs, scene.uuid) if scene else []
        if scene is None or any(part_of(items, part) is None for part in parts):
            return False, "O sistema cria as que faltam: notícia, patrocinador, card e GC. As suas cenas não mudam.", [
                Action("Preparar cenas", "/automacao/preparar-cenas?de=inicio")]
    return True, "Tudo certo.", []


async def _gc(services: Services) -> Result:
    state, roles = services.obs.state, settings_store.roles()
    gc, cameras = resolver.system_scene(state, roles, "gc"), resolver.cameras(state, roles)
    if gc is None or not cameras:
        return False, "Faça antes os dois passos de cima.", []
    without = [scene.name for scene in cameras
               if not any(i.uuid == gc.uuid and i.enabled for i in await read_items(services.obs, scene.uuid))]
    if not without:
        return True, "Letreiro, relógio e cartão aparecem em todas.", []
    return False, f"Falta em: {', '.join(without)}. É o letreiro de notícias, o relógio e o cartão do programa.", [
        Action("Colocar o GC nas câmeras", "/gc/colocar?de=inicio", "gc")]


async def _sound(services: Services) -> Result:
    measured = settings_store.get_raw(KEY_SOUND_CHECK) or {"ok": False, "texto": "Com a rádio tocando, meça o som."}
    silent = await control.silent_cameras(services)
    actions = [Action(f"Levar o som para {camera}", "/controle/levar-som?de=inicio", "audio", fields={"cena": camera})
               for camera in silent]
    text = measured["texto"]
    if silent:
        text += " Ficariam mudas: " + "; ".join(f"{camera} (sem {', '.join(names)})" for camera, names in silent.items()) + "."
    return measured["ok"] and not silent, text, [*actions, Action("Medir agora", "/controle/medir-som?de=inicio", "ver_estado")]
