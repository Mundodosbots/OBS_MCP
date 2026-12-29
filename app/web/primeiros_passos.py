"""Lista "Primeiros passos" do Início: o que falta para a rádio poder ligar o modo automático e o que fazer em cada item."""

from __future__ import annotations

from dataclasses import dataclass, field

from app import control, settings_store
from app.obs import resolver
from app.obs.client import ObsError
from app.obs.items import read_items
from app.obs.scenes import incomplete
from app.ops import sponsor_status
from app.services import Services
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
    if state.connected or state.loading:
        connected = Step("OBS conectado", state.connected, state.error or "Tudo certo.")
    else:
        connected = Step("OBS conectado", False, (
            f"{state.error} No OBS, em Ferramentas > Configurações do servidor WebSocket, marque 'Ativar servidor WebSocket'; "
            "a porta e a senha ficam no botão 'Mostrar informações de conexão'."),
            [Action("Ler do OBS deste PC", "/sistema/obs/deste-pc?de=inicio", "sistema"),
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
    return [*steps, _sponsors(), _automation(services)]


def _sponsors() -> Step:
    title, active = "Patrocinador cadastrado", sponsors.list_sponsors(active_only=True)
    if not active:
        return Step(title, False, "Sem patrocinador, só as notícias entram.",
                    [Action("Cadastrar", "/patrocinadores/novo", "patrocinadores", link=True)])
    cards, now = [s for s in active if not s.on_full], {s.id for s in sponsors.eligible_sponsors()}
    ready = [s for s in active if s.on_full and (s.id in now or sponsor_status(s) == "ok")]  # ok: só não é deste programa
    out = [f"{s.name} ({sponsor_status(s)})" for s in active if s.on_full and s not in ready]
    text = " ".join([f"{len(ready)} no rodízio."] * bool(ready) + [f"{len(cards)} só nos cards das telas."] * bool(cards))
    text = text or "Nenhum pode entrar ainda."
    return Step(title, bool(ready or cards), f"{text} Fora do rodízio: {', '.join(out)}." if out else text,
                [Action("Ver", "/patrocinadores", "patrocinadores", link=True)] if out else [])


def _automation(services: Services) -> Step:
    now = services.engine.status()
    off = now["estado"] == "DESLIGADO"
    # uma pausa é do dia a dia, não um passo que falta
    return Step("Modo automático ligado", now["estado"] not in ("DESLIGADO", "ERRO"),
                "Quando o resto estiver pronto, use o botão LIGAR." if off else f"{now['estado_texto']}.")


Result = tuple[bool, str, list[Action]]


async def _cameras(services: Services) -> Result:
    found = resolver.cameras(services.obs.state, settings_store.roles())
    if found:
        return True, f"{', '.join(scene.name for scene in found)}.", []
    return False, "Marque quais cenas do OBS são câmeras.", [Action("Escolher", "/automacao", link=True)]


async def _scenes(services: Services) -> Result:
    if not await incomplete(services.obs):
        return True, "Tudo certo.", []
    what = "O sistema cria as que faltam: notícia, patrocinador, card e GC. As suas cenas não mudam."
    return False, f"{what}{_alone(services)}", [Action("Preparar cenas", "/automacao/preparar-cenas?de=inicio")]


def _alone(services: Services) -> str:
    """O que dizer de um item que o zelador resolve sem ninguém clicar."""
    keeper = services.keeper
    if not keeper.enabled():
        return ""
    if keeper.problem:
        return f" Não deu para fazer sozinho: {keeper.problem}"
    if waiting := keeper.waiting_for():
        return f" Para não mexer com {waiting} no ar, ele espera ela parar. Se quiser agora, use o botão."
    return " Ele faz isso sozinho, em alguns segundos."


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


async def _sound(_services: Services) -> Result:
    measured = settings_store.sound()
    actions = [Action(f"Levar o som para {camera}", "/controle/levar-som?de=inicio", "audio", fields={"cena": camera})
               for camera in measured.faltam]
    return measured.ok and not measured.faltam, control.sound_text(measured), [
        *actions, Action("Medir agora", "/controle/medir-som?de=inicio", "ver_estado")]
