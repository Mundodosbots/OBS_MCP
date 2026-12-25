"""Cena avulsa montada com um layout pronto: leva o som da rádio, e um pedido errado não deixa nada pela metade."""

from __future__ import annotations

import pytest

from app import control, settings_store
from app.obs import items
from app.obs.client import ObsError
from app.settings_store import RolesConfig

RADIO, GUEST = "Áudio da mesa", "Voz do convidado"
BOTH = [GUEST, RADIO]


@pytest.fixture
def sim(simulator):
    return simulator.sim


@pytest.fixture
async def guest(services, sim, simulator):
    """Cena só com o microfone do convidado, e a CAM LADO sem o som da rádio."""
    def build() -> None:
        sim.add_input(GUEST, "wasapi_input_capture", sim.add_scene("CONVIDADO"))
        lado = sim.scene("CAM LADO")
        lado.items = [i for i in lado.items if i.source != sim.input(RADIO).uuid]

    simulator.run(build)
    await services.obs.refresh()


async def build(services, camera: str = "", **fields: str) -> str:
    return await control.use_layout(services, "noticia", {"titulo": "Entrevista", **fields}, scene_name="ENTREVISTA",
                                    camera=camera)


def heard(sim) -> list[str]:
    return sorted(sim.sounding(sim.frame))


@pytest.mark.parametrize("camera", ["CONVIDADO", "CAM LADO", ""])
async def test_cena_nova_leva_o_som_da_radio_e_o_da_janelinha(services, sim, guest, camera):
    await build(services, camera)
    sim.sound_log.clear()
    await control.cut_to(services, "ENTREVISTA")
    assert heard(sim) == (BOTH if camera == "CONVIDADO" else [RADIO])
    assert all(RADIO in sounding for sounding in sim.sound_log)


@pytest.mark.parametrize("studio", [False, True])
@pytest.mark.parametrize("camera", ["CAM LADO", "CAM FRENTE", ""])
async def test_trocar_a_janelinha_com_a_cena_no_ar_nao_cala_ninguem(services, sim, simulator, guest, studio, camera):
    """O microfone do convidado vem dentro da cena que está na janelinha: tirá-la dali não pode calá-lo."""
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": studio}))
    await build(services, "CONVIDADO")
    await control.cut_to(services, "ENTREVISTA")
    sim.sound_log.clear()
    await build(services, camera)
    assert heard(sim) == BOTH  # uma vez cada: repetido, soaria dobrado
    assert sim.sound_log and all(sounding >= set(BOTH) for sounding in sim.sound_log)
    await control.cut_to(services, "CAM FRENTE")
    await build(services, camera)  # fora do ar, o microfone que ficou aberto só por isso é fechado
    await control.cut_to(services, "ENTREVISTA")
    assert heard(sim) == [RADIO]


async def test_titulo_novo_com_a_cena_no_ar_e_nenhuma_camera_escolhida(services, sim):
    settings_store.save(settings_store.KEY_ROLES, RolesConfig())
    await build(services)
    await control.cut_to(services, "ENTREVISTA")
    before = [(i.source, i.enabled) for i in sim.scene("ENTREVISTA").items]
    await build(services, titulo="Agora outro assunto")
    assert "outro%20assunto" in sim.input("ENTREVISTA (arte)").settings["url"]
    assert [(i.source, i.enabled) for i in sim.scene("ENTREVISTA").items] == before


@pytest.mark.parametrize(("wrong", "problem"), [
    ({"imagem": "Z:/nao/existe.jpg"}, "Não achei essa imagem"), ({"título": "x"}, "não tem o campo"),
    ({"camera": "CAM QUE NÃO EXISTE"}, "CAM QUE NÃO EXISTE")])
async def test_pedido_errado_nao_deixa_cena_pela_metade(services, sim, wrong, problem):
    before = {scene.name for scene in sim.scenes.values()}
    with pytest.raises(ObsError, match=problem):
        await build(services, **wrong)
    assert {scene.name for scene in sim.scenes.values()} == before
    assert "pronta" in await build(services)


async def test_cena_que_ficou_pela_metade_e_aproveitada(services, sim, simulator):
    """O OBS fechou enquanto a cena era montada: ela só tem coisas nossas."""
    half = simulator.run(lambda: sim.add_scene("ENTREVISTA"))
    simulator.run(lambda: sim.add_input("ENTREVISTA (fundo)", "color_source", half))
    assert "pronta" in await build(services)
    theirs = simulator.run(lambda: sim.add_scene("ABERTURA"))
    simulator.run(lambda: sim.add_input("Logo", "image_source", theirs))
    with pytest.raises(ObsError, match="escolha outro nome"):
        await control.use_layout(services, "noticia", {"titulo": "x"}, scene_name="ABERTURA")
    assert [i.source for i in theirs.items] == [sim.input("Logo").uuid]


async def test_a_cena_nao_aparece_dentro_dela_mesma(services, sim):
    await build(services)
    with pytest.raises(ObsError, match="não podem ser a mesma"):
        await build(services, "ENTREVISTA")
    assert items.OFF_SCREEN_X in [i.transform["positionX"] for i in sim.scene("ENTREVISTA").items]
