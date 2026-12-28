"""Zelador: o OBS montado sem ninguém clicar, e o que ele nunca faz."""

from __future__ import annotations

import json

import pytest

from app import settings_store
from app.automation import keeper as keeper_module
from app.db.models import AuditLog
from app.db.session import db_session
from app.obs import local, resolver, scenes
from app.obs.items import fit
from app.obs.simulator import SimulatedObs, SimulatorThread
from app.services import Services
from app.settings_store import SoundMeasure
from app.timeutil import now_utc
from tests.conftest import SENHA_OBS, choose_cameras, configure, eventually

SYSTEM = {"GC", "NOTICIA AUTO", "PATROCINIO AUTO", "PATROCINIO CARD"}


@pytest.fixture
def simulator():
    """Um OBS recém-instalado: uma cena só, vazia."""
    sim = SimulatedObs(SENHA_OBS)
    sim.add_scene("Cena")
    sim.levels |= {"GC (página)": None, "NOTICIA AUTO (arte)": None, "PATROCINIO CARD (arte)": None}  # páginas sem som
    thread = SimulatorThread(sim).start()
    yield thread
    thread.stop()


@pytest.fixture
def sim(simulator):
    return simulator.sim


@pytest.fixture
async def running(sim_env, env, no_internet, monkeypatch):
    """O sistema ligado a ele. O teste é que dá cada volta do zelador."""
    monkeypatch.setattr(keeper_module, "EVERY_S", 3600)
    monkeypatch.setattr(keeper_module, "SOUND_EVERY_S", 0)
    services = Services(env, news_transport=no_internet)
    await services.start()
    await eventually(lambda: services.obs.state.connected)
    yield services
    await services.stop()


async def rounds(services: Services, count: int = 2) -> None:
    """Voltas do zelador com o OBS parado: na primeira ele só olha."""
    for _ in range(count):
        await services.obs.refresh()
        await services.keeper.look()
    await services.obs.refresh()


def names(sim) -> set[str]:
    return {scene.name for scene in sim.scenes.values()}


def top_of(sim, scene: str) -> str:
    source = sim.scene(scene).items[-1].source
    return sim.scenes[source].name if source in sim.scenes else sim.inputs[source].name


# ---------------------------------------------------------- instalação nova
async def test_obs_novo_fica_pronto_sozinho(running, sim):
    await rounds(running)
    roles = settings_store.roles()
    assert [camera.nome for camera in roles.cameras] == ["Cena"] and roles.camera_padrao.nome == "Cena"
    assert names(sim) == {"Cena", *SYSTEM} and top_of(sim, "Cena") == "GC"
    assert resolver.role_problems(running.obs.state, roles) == {}
    said = [event.text for event in running.engine.events]
    with db_session() as session:
        assert [row.detail for row in session.query(AuditLog) if row.action == "montar_obs"] == said and len(said) == 3
    await rounds(running)
    assert len(running.engine.events) == 3  # pronto: não faz mais nada


@pytest.mark.parametrize("studio", [False, True])
async def test_sem_cena_no_ar_entra_a_camera(running, sim, simulator, studio):
    def nothing_on_air() -> None:
        sim.studio, sim.program, sim.preview = studio, "", sim.scene("Cena").uuid if studio else ""

    simulator.run(nothing_on_air)
    await eventually(lambda: running.obs.state.program is None)
    await rounds(running)
    assert sim.program == sim.scene("Cena").uuid
    assert not running.engine.last_manual_change[1].endswith("→ Cena")  # quem cortou foi o sistema, e não uma pessoa


async def test_com_mais_de_uma_cena_quem_escolhe_as_cameras_e_a_pessoa(running, sim, simulator):
    simulator.run(lambda: sim.add_scene("Abertura"))
    await eventually(lambda: len(running.obs.state.scenes) == 2)
    await rounds(running)
    assert settings_store.roles().cameras == [] and SYSTEM < names(sim)
    assert not sim.scene("Cena").items and not sim.scene("Abertura").items  # as cenas dela continuam como estavam
    choose_cameras_named(sim, "Abertura")
    await rounds(running)
    assert top_of(sim, "Abertura") == "GC" and not sim.scene("Cena").items


def choose_cameras_named(sim, *wanted: str) -> None:
    roles = settings_store.roles()
    roles.cameras = [settings_store.CameraRole(uuid=sim.scene(name).uuid, nome=name) for name in wanted]
    settings_store.save(settings_store.KEY_ROLES, roles)


# ------------------------------------------------------------- dia a dia
async def test_cena_apagada_volta(running, sim, simulator):
    await rounds(running)
    simulator.run(lambda: sim.r_RemoveScene({"sceneName": "PATROCINIO CARD"}))
    await eventually(lambda: running.obs.state.scene_by_name("PATROCINIO CARD") is None)
    await rounds(running)
    assert "PATROCINIO CARD" in names(sim)


async def test_camera_colocada_depois_nao_esconde_o_gc_e_logotipo_pequeno_fica(running, sim, simulator):
    await rounds(running)
    webcam = simulator.run(lambda: sim.add_input("Webcam", "dshow_input", sim.scene("Cena")))
    sim.scene("Cena").items[-1].transform.update(fit(0, 0, 1920, 1080))
    assert top_of(sim, "Cena") == "Webcam"
    await rounds(running)
    assert top_of(sim, "Cena") == "GC" and sim.scene("Cena").items[0].source == webcam.uuid
    simulator.run(lambda: sim.add_input("Logo", "image_source", sim.scene("Cena")))
    sim.scene("Cena").items[-1].transform.update(fit(1700, 20, 180, 100))
    await rounds(running)
    assert top_of(sim, "Cena") == "Logo"


async def test_quem_tira_o_gc_da_camera_tem_a_palavra_final(running, sim):
    await rounds(running)
    sim.scene("Cena").items[-1].enabled = False
    await rounds(running)
    assert sim.scene("Cena").items[-1].enabled is False
    sim.scene("Cena").items.clear()
    await rounds(running)
    assert sim.scene("Cena").items == []


async def test_mede_o_som_ate_ele_aparecer(running, sim, simulator):
    await rounds(running)
    assert not settings_store.sound().ok
    simulator.run(lambda: sim.add_input("Mesa", "wasapi_input_capture", sim.scene("Cena")))
    sim.levels["Mesa"] = 0.5
    await rounds(running)
    assert settings_store.sound().ok and "Mesa" in settings_store.sound().texto
    settings_store.save(settings_store.KEY_SOUND_CHECK, SoundMeasure(ok=True, texto="de antes"))
    await rounds(running)
    assert settings_store.sound().texto == "de antes"  # já está bom: não mede mais


# ------------------------------------------------------- quando ele não mexe
@pytest.mark.parametrize("live", ["streaming", "recording"])
async def test_no_ar_espera_e_o_painel_diz_por_que(running, sim, live):
    from app.web.primeiros_passos import list_steps

    setattr(sim, live, True)
    await rounds(running)
    assert names(sim) == {"Cena"} and settings_store.roles().cameras == []
    [step] = [s for s in await list_steps(running) if s.title == "Cenas do sistema criadas no OBS"]
    assert not step.done and "ele espera ela parar" in step.text and step.actions
    setattr(sim, live, False)
    await rounds(running)
    assert SYSTEM < names(sim)


async def test_desligado_nas_regras_nao_faz_nada(running, sim):
    configure(montar_sozinho=False)
    await rounds(running, 3)
    assert names(sim) == {"Cena"} and not running.engine.events


async def test_outra_colecao_de_cenas_fica_como_esta(running, sim):
    choose_cameras()  # câmeras que não existem neste OBS
    await rounds(running, 3)
    assert names(sim) == {"Cena"}


async def test_espera_o_obs_parar_de_mudar(running, sim, simulator):
    await rounds(running, 1)
    simulator.run(lambda: sim.add_scene("Outra"))
    await eventually(lambda: len(running.obs.state.scenes) == 2)
    await rounds(running, 1)
    assert names(sim) == {"Cena", "Outra"}
    await rounds(running, 1)
    assert SYSTEM < names(sim)


async def test_defeito_aparece_no_painel_e_ele_tenta_de_novo(running, sim, monkeypatch):
    from app.web.primeiros_passos import list_steps

    monkeypatch.setattr(keeper_module, "EVERY_S", 0.05)
    sim.fail["CreateScene"] = 600
    task = running._tasks.spawn(running.keeper.run_forever(running._stop), "zelador-do-teste")
    await eventually(lambda: running.keeper.problem)
    [step] = [s for s in await list_steps(running) if s.title == "Cenas do sistema criadas no OBS"]
    assert "Não deu para fazer sozinho" in step.text and "CreateScene" in step.text
    sim.fail.clear()
    await eventually(lambda: not running.keeper.problem and SYSTEM < names(sim))
    task.cancel()


# ---------------------------------------------------------- senha que mudou
def install_obs(port: int, password: str) -> None:
    root = local.USERS / "estudio" / "AppData" / "Roaming" / "obs-studio" / "plugin_config" / "obs-websocket"
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.json").write_text(json.dumps(
        {"server_enabled": True, "server_password": password, "server_port": port}))


async def test_senha_nova_do_obs_e_lida_sozinha(running, sim, simulator):
    simulator.close()
    sim.password = "outra-senha"
    simulator.open()
    await eventually(lambda: running.obs.refused)
    await running.keeper.look()
    assert not running.obs.state.connected  # não achou a senha em lugar nenhum
    install_obs(simulator.port, "outra-senha")
    await running.keeper.look()
    assert running.obs.state.connected and not running.obs.refused
    told = running.engine.events[-1].text
    assert "senha do OBS mudou" in told and "outra-senha" not in told


async def test_so_a_senha_e_trocada_e_so_se_funcionar(running, sim, simulator):
    before = settings_store.system()
    current = running.obs.connection
    install_obs(simulator.port + 1, "x")  # outro OBS, noutra porta: não é o que a pessoa configurou
    assert not await local.renew_password(current)
    install_obs(simulator.port, "senha-errada")
    assert not await local.renew_password(current)
    assert settings_store.system() == before


# -------------------------------------------------------- câmera por ligar
async def test_noticia_sem_imagem_na_camera_entra_sem_a_janelinha(running, sim, simulator):
    from app.automation import content
    from app.news.collector import PreparedNews

    await rounds(running)
    camera, news = running.obs.state.scene_by_name("Cena"), PreparedNews(1, "Título", "", now_utc())
    material = await content.news(running.obs, camera, news)
    assert "sem_camera=1" in sim.input("NOTICIA AUTO (arte)").settings["url"]
    assert "Cena" not in [sim.scenes[i.source].name for i in sim.scene("NOTICIA AUTO").items if i.source in sim.scenes]
    simulator.run(lambda: sim.add_input("Webcam", "dshow_input", sim.scene("Cena")))
    await eventually(lambda: running.obs.state.source_by_name("Webcam"))
    await content.news(running.obs, camera, news)
    assert "sem_camera=1" not in sim.input("NOTICIA AUTO (arte)").settings["url"]
    shown = [i for i in sim.scene("NOTICIA AUTO").items if i.enabled and i.source == sim.input("Webcam").uuid]
    assert len(shown) == 1 and await scenes.has_picture(running.obs, camera) and material.scene.name == "NOTICIA AUTO"
