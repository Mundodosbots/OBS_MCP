"""Troca de cena feita pelo sistema: entra com a transição dele e devolve tudo o que era do operador."""

from __future__ import annotations

import asyncio

import pytest

from app import settings_store
from app.obs import scenes
from app.obs import switcher as switcher_module
from app.obs.client import ObsError
from app.obs.gc import WIPE_EVENT, GcPublisher
from app.obs.switcher import DRY_CUT, OperatorTookOver, Switcher
from app.settings_store import TransitionConfig
from tests.conftest import choose_cameras, eventually

FADE = TransitionConfig(tipo="fade", duracao_ms=80)


@pytest.fixture
def sim(simulator):
    """O operador usa corte seco, com 300 ms guardados no Esmaecer. Cada cena tem a sua câmera."""
    sim = simulator.sim
    sim.add_scene("ARTE")
    sim.add_input("fundo da arte", "color_source", sim.scene("ARTE"))
    return sim


def scene(obs, name):
    return obs.state.scene_by_name(name)


async def _ready(obs):
    await eventually(lambda: scene(obs, "ARTE"))
    return Switcher(obs)


def assert_operator_setup(sim):
    assert (sim.transition, sim.duration_ms) == ("Cortar", 300)


async def test_entra_esmaecendo_e_devolve_a_transicao(obs, sim):
    switcher = await _ready(obs)
    used = []
    sim.once("SceneTransitionStarted", lambda: used.append((sim.transition, sim.duration_ms)))
    result = await switcher.cut(scene(obs, "ARTE"), FADE)
    assert result.before.name == "CAM FRENTE"
    assert used == [("Esmaecer", 80)]
    assert sim.on_screen == "ARTE"
    assert_operator_setup(sim)


async def test_corte_seco_com_o_operador_no_esmaecer(obs, sim):
    switcher = await _ready(obs)
    sim.transition, sim.duration_ms = "Esmaecer", 700
    await obs.refresh()
    await switcher.cut(scene(obs, "ARTE"), DRY_CUT)
    assert sim.on_screen == "ARTE"
    assert (sim.transition, sim.duration_ms) == ("Esmaecer", 700)


@pytest.mark.parametrize("operator", ["Cortar", "Esmaecer"])
async def test_modo_estudio_devolve_o_preview(obs, sim, simulator, operator):
    switcher = await _ready(obs)
    sim.transition = operator
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": True}))
    lado, frente = sim.scene("CAM LADO").uuid, sim.scene("CAM FRENTE").uuid
    sim.preview = lado
    await switcher.cut(scene(obs, "ARTE"), FADE, give_back_preview=True)
    assert (sim.on_screen, sim.preview) == ("ARTE", lado)
    await switcher.cut(scene(obs, "CAM FRENTE"), FADE, give_back_preview=True)
    assert (sim.on_screen, sim.preview) == ("CAM FRENTE", lado)
    assert (sim.transition, sim.duration_ms) == (operator, 300)
    # sem pedir, fica como o OBS faz: a cena que saiu vai para o preview
    await switcher.cut(scene(obs, "ARTE"), FADE)
    await eventually(lambda: sim.preview == frente)


async def test_preview_com_a_mesma_cena_que_entra(obs, sim, simulator):
    """O OBS só joga a cena que saiu no preview depois de avisar o fim: ele parece certo e deixa de estar."""
    switcher = await _ready(obs)
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": True}))
    frente, swaps = sim.scene("CAM FRENTE").uuid, []
    await switcher.cut(scene(obs, "ARTE"), FADE)
    await eventually(lambda: sim.preview == frente)
    sim.once("CurrentPreviewSceneChanged", lambda: swaps.append(sim.preview))
    await switcher.cut(scene(obs, "CAM FRENTE"), DRY_CUT, give_back_preview=True)
    await eventually(lambda: swaps)
    assert swaps == [sim.scene("ARTE").uuid]
    await eventually(lambda: sim.preview == frente, 3)


async def test_preview_que_o_operador_trocou_no_meio_fica(obs, sim, simulator):
    switcher = await _ready(obs)
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": True}))
    sim.preview = sim.scene("CAM FRENTE").uuid
    other = simulator.run(lambda: sim.add_scene("VINHETA")).uuid
    sim.once("CurrentPreviewSceneChanged", lambda: setattr(sim, "preview", other))
    await switcher.cut(scene(obs, "ARTE"), FADE, give_back_preview=True)
    assert sim.preview == other


@pytest.mark.parametrize(("picked", "expected"), [
    (["INTERVALO"], "INTERVALO"), (["VINHETA", "INTERVALO", "CAM FRENTE"], "INTERVALO"),
    (["CAM FRENTE"], "CAM LADO"), (["ARTE"], "CAM LADO")])  # estas duas, o próprio OBS pode ter posto lá: não dá para saber
async def test_preview_escolhido_durante_a_transicao_nao_se_perde(obs, sim, simulator, picked, expected):
    """No fim da transição o OBS joga no preview a cena que saiu do ar, por cima da que o operador acabou de escolher."""
    switcher = await _ready(obs)
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": True}))
    for name in ("INTERVALO", "VINHETA"):
        simulator.run(lambda name=name: sim.add_scene(name))
    saved = []
    for target in ("ARTE", "CAM FRENTE"):  # na entrada e na volta
        sim.preview = sim.scene("CAM LADO").uuid
        sim.once("SceneTransitionStarted", lambda: [sim._set_preview(sim.scene(name).uuid) for name in picked])
        await switcher.cut(scene(obs, target), FADE, give_back_preview=True, remember=lambda s: saved.append(s and s.preview))
        assert (sim.on_screen, sim.scenes[sim.preview].name) == (target, expected)
        assert saved[-2:] == [sim.scene(expected).uuid, None]


async def test_transicao_propria_da_cena_e_tirada_e_devolvida(obs, sim):
    switcher = await _ready(obs)
    sim.scene("ARTE").override = ("Esmaecer", 900)
    overrides = []
    sim.once("SceneTransitionStarted", lambda: overrides.append(sim.scene("ARTE").override))
    await switcher.cut(scene(obs, "ARTE"), FADE)
    assert overrides == [None]
    assert sim.scene("ARTE").override == ("Esmaecer", 900)


async def test_operador_corta_no_meio_da_transicao(obs, sim):
    switcher = await _ready(obs)
    lado = sim.scene("CAM LADO").uuid
    sim.once("SceneTransitionStarted", lambda: sim.cut(lado))
    await switcher.cut(scene(obs, "ARTE"), FADE)
    assert sim.on_screen == "CAM LADO"
    assert_operator_setup(sim)


@pytest.mark.parametrize("duplicate", [True, False])
async def test_modo_estudio_ignora_o_corte_no_meio_e_o_sistema_refaz(obs, sim, simulator, duplicate):
    switcher = await _ready(obs)
    sim.duplicate = duplicate
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": True}))
    lado = sim.scene("CAM LADO").uuid
    sim.once("SceneTransitionStarted", lambda: sim.cut(lado))
    await switcher.cut(scene(obs, "ARTE"), FADE)
    # sem o conserto, o OBS diria CAM LADO com a arte ainda na tela
    assert (obs.state.program.name, sim.on_screen) == ("CAM LADO", "CAM LADO")
    assert_operator_setup(sim)


def before(sim, request: str, action, *, nth: int = 1) -> None:
    """Faz algo logo antes de o OBS atender o enésimo pedido deste tipo."""
    original, left = getattr(sim, request), [nth]

    def answer(data):
        left[0] -= 1
        if not left[0]:
            setattr(sim, request, original)
            action()
        return original(data)

    setattr(sim, request, answer)


@pytest.mark.parametrize("moment", ["ainda no esmaecer", "conferindo", "escolhendo o Cortar", "indo refazer", "refeito"])
@pytest.mark.parametrize("second", ["ARTE", "VINHETA"])
async def test_segundo_corte_do_operador_durante_o_conserto(obs, sim, simulator, moment, second):
    """Modo estúdio: o 1º corte dele caiu no meio do nosso esmaecer e o OBS ignorou; o 2º cai enquanto o sistema conserta.
    No fim, o nome e a imagem são os da cena pedida por último (ARTE é a que já está na tela)."""
    switcher = await _ready(obs)
    simulator.run(lambda: sim.add_input("fundo da vinheta", "color_source", sim.add_scene("VINHETA")))
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": True}))
    done = []

    def cut_again() -> None:
        sim.cut(sim.scene(second).uuid)
        done.append(second)

    def first_cut() -> None:
        sim.cut(sim.scene("CAM LADO").uuid)
        match moment:
            case "ainda no esmaecer":
                cut_again()
            case "conferindo":
                before(sim, "r_GetSourceActive", cut_again)
            case "escolhendo o Cortar":
                before(sim, "r_SetCurrentSceneTransition", cut_again)
            case "indo refazer":  # depois de conferir pela segunda vez, já com o Cortar escolhido
                before(sim, "r_GetSourceActive", lambda: before(sim, "r_GetSceneList", cut_again), nth=3)
            case "refeito":
                before(sim, "r_SetCurrentProgramScene", lambda: sim.later(0, cut_again))

    sim.once("SceneTransitionStarted", first_cut)
    await switcher.cut(scene(obs, "ARTE"), FADE)
    await eventually(lambda: sim.running is None)
    await obs.refresh()
    assert done
    assert (obs.state.program.name, sim.on_screen) == (second, second)
    assert_operator_setup(sim)


@pytest.mark.parametrize(("before", "name", "ms"), [("Esmaecer", "Esmaecer", 700), ("Cortar", "Esmaecer", 700)])
async def test_duracao_que_o_operador_muda_durante_a_troca_fica(obs, sim, before, name, ms):
    switcher = await _ready(obs)
    sim.transition = before
    sim.once("SceneTransitionStarted", lambda: setattr(sim, "duration_ms", ms))
    await switcher.cut(scene(obs, "ARTE"), FADE)
    assert (sim.transition, sim.duration_ms) == (name, ms)


async def test_transicao_que_o_operador_escolhe_durante_a_troca_fica_com_a_duracao_dele(obs, sim):
    switcher = await _ready(obs)
    sim.transitions["Deslizar"] = "slide_transition"
    sim.once("SceneTransitionStarted", lambda: setattr(sim, "transition", "Deslizar"))
    await switcher.cut(scene(obs, "ARTE"), FADE)
    assert (sim.transition, sim.duration_ms) == ("Deslizar", 300)


async def test_cena_do_ar_apagada_no_modo_estudio(obs, sim, simulator):
    """O OBS fica sem cena no ar, com a imagem da apagada na tela, e não responde a `GetCurrentProgramScene`."""
    switcher = await _ready(obs)
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": True}))
    simulator.run(lambda: sim.r_RemoveScene({"sceneName": "CAM FRENTE"}))
    await eventually(lambda: obs.state.program is None)
    result = await switcher.cut(scene(obs, "CAM LADO"), DRY_CUT)
    assert (result.before, sim.on_screen, obs.state.program.name) == (None, "CAM LADO", "CAM LADO")


async def test_espera_a_transicao_que_ja_estava_rodando(obs, sim, simulator):
    switcher = await _ready(obs)
    sim.transition, sim.duration_ms = "Esmaecer", 150
    simulator.run(lambda: sim.cut(sim.scene("CAM LADO").uuid))
    await eventually(lambda: obs.in_transition)
    result = await switcher.cut(scene(obs, "ARTE"), FADE)
    assert result.before.name == "CAM LADO"
    assert (sim.transition, sim.duration_ms) == ("Esmaecer", 150)


async def test_cancelar_quem_pediu_nao_deixa_nada_pela_metade(obs, sim):
    switcher = await _ready(obs)
    asking = asyncio.create_task(switcher.cut(scene(obs, "ARTE"), FADE))
    await eventually(lambda: sim.running is not None)
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    await eventually(lambda: not switcher._running)
    assert sim.on_screen == "ARTE"
    assert_operator_setup(sim)


async def test_anota_o_que_e_do_operador_antes_de_mexer(obs, sim, simulator):
    switcher = await _ready(obs)
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": True}))
    await eventually(lambda: obs.state.studio_mode)
    notes = []
    await switcher.cut(scene(obs, "ARTE"), FADE, give_back_preview=True,
                       remember=lambda setup: notes.append((setup and setup.to_json(), sim.transition, sim.duration_ms)))
    first, second, last = notes
    assert first[0]["transition"] == "Cortar" and first[1:] == ("Cortar", 300)
    assert second[0]["duration_ms"] == 300 and second[2] == 300
    assert last[0] is None and last[1:] == ("Cortar", 300)


async def test_queda_no_meio_mantem_a_anotacao(obs, sim, simulator):
    switcher = await _ready(obs)
    notes = []
    def crash():
        sim.password = "outra"  # não deixa reconectar no meio do teste
        return sim.drop_clients()

    sim.once("SceneTransitionStarted", crash)
    with pytest.raises(ObsError):
        await switcher.cut(scene(obs, "ARTE"), FADE, remember=notes.append)
    assert notes[-1] is not None


async def test_cortar_para_a_cena_que_ja_esta_no_ar(obs, sim):
    switcher = await _ready(obs)
    count = len(sim.picture_log)
    await switcher.cut(scene(obs, "CAM FRENTE"), FADE)
    assert len(sim.picture_log) == count
    assert_operator_setup(sim)


# ----------------------------------------------------------------- vinheta
WIPE = TransitionConfig(tipo="vinheta", duracao_ms=80)


@pytest.fixture
async def wiping(obs, sim, monkeypatch):
    """O sistema com o GC nas câmeras. A vinheta cobre a tela em 0,1 s."""
    monkeypatch.setattr(settings_store, "WIPE_COVERS_S", 0.1)
    await _ready(obs)
    choose_cameras()
    await scenes.prepare(obs)
    await obs.refresh()
    await scenes.put_gc(obs, scene(obs, "CAM FRENTE"))
    return Switcher(obs, GcPublisher(obs))


def wipes(sim) -> list[str]:
    return [event["event_data"].get("rotulo", "PAROU") for event in sim.vendor_events if event["event_name"] == WIPE_EVENT]


async def test_vinheta_cobre_a_tela_antes_do_corte_seco(obs, sim, wiping):
    sim.transition, sim.duration_ms = "Esmaecer", 700
    seen = []
    sim.once("SceneTransitionStarted", lambda: seen.append((wipes(sim), sim.transition)))
    await wiping.cut(scene(obs, "NOTICIA AUTO"), WIPE, only_from=scene(obs, "CAM FRENTE"))
    assert seen == [(["NOTÍCIA"], "Cortar")] and sim.on_screen == "NOTICIA AUTO"
    await wiping.cut(scene(obs, "CAM FRENTE"), WIPE)
    assert wipes(sim) == ["NOTÍCIA", ""] and sim.on_screen == "CAM FRENTE"
    assert (sim.transition, sim.duration_ms) == ("Esmaecer", 700)


@pytest.mark.parametrize("why", ["sem_gc_na_outra", "gc_escondido", "imagem_por_cima", "gc_com_defeito"])
async def test_sem_poder_passar_a_vinheta_esmaece(obs, sim, simulator, wiping, why):
    target, camera = "NOTICIA AUTO", sim.scene("CAM FRENTE")
    if why == "sem_gc_na_outra":
        target = "ARTE"
    elif why == "gc_escondido":
        camera.items[-1].enabled = False
    elif why == "imagem_por_cima":
        simulator.run(lambda: sim.add_input("Tela cheia", "image_source", camera))
    else:
        wiping.curtain.error = "a página não respondeu"
    used = []
    sim.once("SceneTransitionStarted", lambda: used.append((sim.transition, sim.duration_ms)))
    await wiping.cut(scene(obs, target), WIPE)
    assert used == [("Esmaecer", 80)] and wipes(sim) == [] and sim.on_screen == target
    assert_operator_setup(sim)


async def test_vinheta_que_falha_na_hora_vira_corte_seco(obs, sim, wiping):
    sim.fail["CallVendorRequest"] = 600
    await wiping.cut(scene(obs, "NOTICIA AUTO"), WIPE)
    assert sim.on_screen == "NOTICIA AUTO"


@pytest.mark.parametrize("studio", [False, True])
async def test_desistir_no_meio_da_vinheta_nao_poe_a_cena_no_ar(obs, sim, wiping, monkeypatch, studio):
    monkeypatch.setattr(settings_store, "WIPE_COVERS_S", 30)
    monkeypatch.setattr(switcher_module, "SWAP_S", 30)  # nada saiu do ar: não pode esperar a troca do preview
    sim.transition, sim.duration_ms, sim.studio = "Esmaecer", 700, studio
    sim.preview = sim.scene("CAM LADO").uuid if studio else ""
    await obs.refresh()
    entering = asyncio.create_task(wiping.cut(scene(obs, "NOTICIA AUTO"), WIPE, give_back_preview=True))
    await eventually(lambda: wipes(sim))
    entering.cancel()
    await asyncio.wait_for(wiping.idle(), 5)
    assert wipes(sim) == ["NOTÍCIA", "PAROU"] and "NOTICIA AUTO" not in sim.picture_log
    assert (sim.transition, sim.duration_ms) == ("Esmaecer", 700)
    assert not studio or sim.preview == sim.scene("CAM LADO").uuid


async def test_quem_corta_durante_a_vinheta_fica_com_a_cena_dele(obs, sim, simulator, wiping):
    entering = asyncio.create_task(wiping.cut(scene(obs, "NOTICIA AUTO"), WIPE, only_from=scene(obs, "CAM FRENTE")))
    await eventually(lambda: wipes(sim))
    simulator.run(lambda: sim.cut(sim.scene("CAM LADO").uuid))
    with pytest.raises(OperatorTookOver, match="CAM LADO"):
        await entering
    assert sim.on_screen == "CAM LADO"
