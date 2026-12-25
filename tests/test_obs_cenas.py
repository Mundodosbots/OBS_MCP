"""Cenas do sistema: criação, conserto, janelinha da câmera e o som da rádio dentro delas."""

from __future__ import annotations

import asyncio

import pytest

from app import settings_store
from app.obs import items, media, resolver, scenes, sound
from app.obs.client import ObsError
from app.settings_store import CameraRole, ObsRef, RolesConfig
from tests.conftest import eventually

BOX = (1400.0, 694.0, 480.0, 270.0)


def choose_cameras(*names: str) -> None:
    roles = settings_store.roles()
    roles.cameras = [CameraRole(nome=name) for name in names]
    settings_store.save(settings_store.KEY_ROLES, roles)


def snapshot(sim, names):
    return {n: [(i.source, i.enabled, i.locked, dict(i.transform)) for i in sim.scene(n).items] for n in names}


async def show_in_window(obs, scene, camera):
    """O que uma inserção faz: a câmera na janelinha e o som dela na cena, de uma vez."""
    changes = await scenes.window_changes(obs, scene, camera, BOX)
    await sound.carry(obs, await sound.audible(obs, camera.uuid), scene.uuid, changes)


async def prepared(obs, sim):
    done = await scenes.prepare(obs)
    await obs.refresh()
    return done


async def test_prepara_cria_tudo_uma_vez_so_e_nao_mexe_no_que_e_do_operador(obs, simulator):
    sim = simulator.sim
    before = snapshot(sim, ("CAM FRENTE", "CAM LADO"))
    assert await prepared(obs, sim) == [
        "cena 'GC' criada", "cena 'NOTICIA AUTO' criada", "cena 'PATROCINIO AUTO' criada", "cena 'PATROCINIO CARD' criada",
    ]
    everything = snapshot(sim, [s.name for s in sim.scenes.values()])
    assert [sim.inputs[i.source].name if i.source in sim.inputs else sim.scenes[i.source].name
            for i in sim.scene("PATROCINIO AUTO").items] == [
        "PATROCINIO AUTO (fundo)", "PATROCINIO AUTO (imagem)", "PATROCINIO AUTO (vídeo)", "GC"]
    assert sim.input("PATROCINIO AUTO (vídeo)").muted
    assert await prepared(obs, sim) == []
    assert snapshot(sim, [s.name for s in sim.scenes.values()]) == everything
    assert snapshot(sim, ("CAM FRENTE", "CAM LADO")) == before
    assert sim.on_screen == "CAM FRENTE"
    problems = resolver.role_problems(obs.state, settings_store.roles())
    assert list(problems) == ["cameras"]


async def test_prepara_conserta_o_que_foi_apagado(obs, simulator):
    sim = simulator.sim
    await prepared(obs, sim)
    art = sim.scene("NOTICIA AUTO").items[1]
    assert sim.inputs[art.source].name == "NOTICIA AUTO (arte)"
    sim.scene("NOTICIA AUTO").items.remove(art)  # tirada da cena, mas ainda existe no OBS
    simulator.run(lambda: sim.r_RemoveScene({"sceneName": "PATROCINIO CARD"}))
    assert await prepared(obs, sim) == ["cena 'NOTICIA AUTO' consertada (arte)", "cena 'PATROCINIO CARD' criada"]
    assert [sim.inputs[i.source].name for i in sim.scene("NOTICIA AUTO").items[:2]] == [
        "NOTICIA AUTO (fundo)", "NOTICIA AUTO (arte)"]


async def test_cena_do_operador_com_o_mesmo_nome_e_respeitada(obs, simulator):
    sim = simulator.sim
    theirs = simulator.run(lambda: sim.add_scene("GC"))
    simulator.run(lambda: sim.add_input("Logo", "image_source", theirs))
    await prepared(obs, sim)
    assert [sim.inputs[i.source].name for i in theirs.items] == ["Logo"]
    assert settings_store.roles().gc.nome == "GC (sistema)"


async def test_cena_do_sistema_renomeada_continua_valendo(obs, simulator):
    sim = simulator.sim
    await prepared(obs, sim)
    sim.scene("NOTICIA AUTO").name = "Notícia"
    await eventually(lambda: settings_store.roles().noticia.nome == "Notícia")
    assert await prepared(obs, sim) == []


async def test_papeis_religados_pelo_nome_quando_as_cenas_sao_refeitas(obs, simulator):
    choose_cameras("CAM FRENTE")
    await prepared(obs, simulator.sim)
    roles = settings_store.roles()
    for ref in (roles.cameras[0], roles.gc):
        ref.uuid = "de-outra-instalacao"
    settings_store.save(settings_store.KEY_ROLES, roles)
    resolver.sync_roles(obs.state)
    roles = settings_store.roles()
    assert roles.cameras[0].uuid == obs.state.scene_by_name("CAM FRENTE").uuid
    assert roles.gc.uuid == obs.state.scene_by_name("GC").uuid


async def test_gc_por_cima_da_camera_so_quando_pedido(obs, simulator):
    sim = simulator.sim
    await prepared(obs, sim)
    camera = obs.state.scene_by_name("CAM FRENTE")
    assert await scenes.put_gc(obs, camera) is True
    assert await scenes.put_gc(obs, camera) is False
    assert sim.scene("CAM FRENTE").items[-1].source == sim.scene("GC").uuid
    with pytest.raises(ObsError, match="dentro dele mesmo"):
        await scenes.put_gc(obs, obs.state.scene_by_name("GC"))


# ---------------------------------------------------------------- janelinha
async def test_janelinha_usa_a_imagem_da_camera_e_nao_a_cena(obs, simulator):
    sim = simulator.sim
    choose_cameras("CAM FRENTE", "CAM LADO")
    await prepared(obs, sim)
    news = obs.state.scene_by_name("NOTICIA AUTO")
    frente, lado = obs.state.scene_by_name("CAM FRENTE"), obs.state.scene_by_name("CAM LADO")
    await show_in_window(obs, news, frente)
    await show_in_window(obs, news, lado)
    shown = {sim.inputs[i.source].name: i.enabled for i in sim.scene("NOTICIA AUTO").items if i.source in sim.inputs}
    assert (shown["Webcam da frente"], shown["Webcam do lado"]) == (False, True)
    # por cima da arte e por baixo do GC
    order = [i.source for i in sim.scene("NOTICIA AUTO").items]
    assert order.index(sim.input("NOTICIA AUTO (arte)").uuid) < order.index(sim.input("Webcam do lado").uuid)
    assert order[-1] == sim.scene("GC").uuid


async def test_janelinha_ajustada_a_mao_e_respeitada(obs, simulator):
    sim = simulator.sim
    choose_cameras("CAM FRENTE")
    await prepared(obs, sim)
    news, frente = obs.state.scene_by_name("NOTICIA AUTO"), obs.state.scene_by_name("CAM FRENTE")
    await show_in_window(obs, news, frente)
    item = next(i for i in sim.scene("NOTICIA AUTO").items if i.source == sim.input("Webcam da frente").uuid)
    item.transform.update(positionX=1300.0, boundsWidth=600.0)
    assert await scenes.window_changes(obs, news, frente, BOX) == {}
    assert (item.transform["positionX"], item.transform["boundsWidth"], item.enabled) == (1300.0, 600.0, True)


async def test_janelinha_escolhida_a_mao_e_cena_sem_video(obs, simulator):
    sim = simulator.sim
    empty = simulator.run(lambda: sim.add_scene("SÓ LOGO"))
    simulator.run(lambda: sim.add_input("Logo", "image_source", empty))
    roles = RolesConfig(cameras=[CameraRole(nome="CAM FRENTE", janela=ObsRef(nome="Webcam do lado")), CameraRole(nome="SÓ LOGO")])
    settings_store.save(settings_store.KEY_ROLES, roles)
    await eventually(lambda: obs.state.scene_by_name("SÓ LOGO"))
    assert (await scenes.camera_source(obs, obs.state.scene_by_name("CAM FRENTE")))[1] == "Webcam do lado"
    # sem imagem de câmera dentro, serve a cena inteira
    assert (await scenes.camera_source(obs, obs.state.scene_by_name("SÓ LOGO")))[1] == "SÓ LOGO"


# ------------------------------------------------------------ som da rádio
async def test_leva_o_som_uma_vez_so_e_fora_da_tela(obs, simulator):
    sim = simulator.sim
    await prepared(obs, sim)
    source, target = sim.scene("CAM FRENTE").uuid, sim.scene("PATROCINIO CARD").uuid
    assert [s.name for s in await sound.missing(obs, source, target)] == ["Áudio da mesa"]  # a webcam não tem microfone
    sim.levels["Webcam da frente"] = 0.0  # tem, e ninguém está falando agora
    assert {s.name for s in await sound.missing(obs, source, target)} == {"Áudio da mesa", "Webcam da frente"}
    sim.input("Webcam da frente").muted = True
    assert [s.name for s in await sound.missing(obs, source, target)] == ["Áudio da mesa"]
    needed = await sound.audible(obs, source)
    assert {s.name for s in await sound.carry(obs, needed, target)} == {"Áudio da mesa", "Webcam da frente"}
    assert await sound.missing(obs, source, target) == []
    assert await sound.carry(obs, needed, target) == []
    placed = [i for i in sim.scene("PATROCINIO CARD").items if i.source == sim.input("Webcam da frente").uuid]
    assert len(placed) == 1
    assert placed[0].transform["positionX"] == items.OFF_SCREEN_X


async def test_som_da_janelinha_nao_entra_dobrado(obs, simulator):
    sim = simulator.sim
    choose_cameras("CAM FRENTE", "CAM LADO")
    await prepared(obs, sim)
    news = obs.state.scene_by_name("NOTICIA AUTO")
    frente, lado = obs.state.scene_by_name("CAM FRENTE"), obs.state.scene_by_name("CAM LADO")
    webcam = sim.input("Webcam da frente").uuid

    def enabled():
        return [i.transform["positionX"] for i in sim.scene("NOTICIA AUTO").items if i.source == webcam and i.enabled]

    await sound.carry(obs, await sound.audible(obs, frente.uuid), news.uuid)  # ainda sem janelinha: entra só pelo som
    assert enabled() == [items.OFF_SCREEN_X]
    await show_in_window(obs, news, frente)
    assert enabled() == [BOX[0]]
    # outra câmera no ar: a webcam da frente não é mais necessária
    await show_in_window(obs, news, lado)
    assert enabled() == []


async def test_som_dentro_de_grupo_e_de_cena_aninhada(obs, simulator):
    sim = simulator.sim

    def build():
        sounds, camera = sim.add_scene("SONS"), sim.scene("CAM FRENTE")
        sim.add_input("Trilha", "ffmpeg_source", sounds)
        sim.add_input("Desligada", "ffmpeg_source", sounds, enabled=False)
        sim.add_item(camera, sounds.uuid)
        group = sim.add_group("Grupo", camera)
        sim.add_input("Celular", "wasapi_input_capture", group)
        sim.add_input("Página com som", "browser_source", group, reroute_audio=True)
        sim.add_input("Página muda", "browser_source", group)

    simulator.run(build)
    await eventually(lambda: obs.state.source_by_name("Página muda"))
    found = {s.name for s in (await sound.audible(obs, sim.scene("CAM FRENTE").uuid)).values()}
    assert found == {"Webcam da frente", "Áudio da mesa", "Trilha", "Celular", "Página com som"}


async def test_medicao_do_som(obs, simulator):
    simulator.sim.levels.update({"Áudio da mesa": 0.5, "Webcam da frente": 0.9})
    simulator.sim.input("Webcam da frente").muted = True
    check = await sound.measure(obs, 0.3)
    assert check.ok and check.text == "Som no ar: Áudio da mesa (-6 dB)."
    simulator.sim.levels["Áudio da mesa"] = 0.0
    await asyncio.sleep(0.1)  # deixa passar as medidas que já estavam a caminho
    check = await sound.measure(obs, 0.3)
    assert not check.ok and "em silêncio" in check.text
    simulator.run(lambda: simulator.sim.levels.update({"Áudio da mesa": None, "Webcam da frente": None}))
    await asyncio.sleep(0.1)
    check = await sound.measure(obs, 0.3)
    assert not check.ok and "Nenhuma fonte" in check.text


# ------------------------------------------------------------------- vídeo
@pytest.fixture
def video(obs, simulator, tmp_path):
    sim = simulator.sim
    files = {name: tmp_path / name for name in ("bom.mp4", "outro.mp4", "quebrado.mp4")}
    for path in files.values():
        path.write_bytes(b"video")
    sim.videos = {str(files["bom.mp4"]): 4.0, str(files["outro.mp4"]): 6.0, str(files["quebrado.mp4"]): None}
    simulator.run(lambda: sim.add_input("player", "ffmpeg_source", sim.add_scene("VÍDEO"), clear_on_media_end=True))
    return files


async def test_confere_o_video_fora_do_ar(obs, simulator, video):
    sim, source = simulator.sim, simulator.sim.input("player")
    assert await media.load(obs, source.uuid, video["bom.mp4"]) == 4.0
    assert await media.load(obs, source.uuid, video["bom.mp4"]) == 4.0  # o mesmo arquivo de novo
    with pytest.raises(media.BadVideo, match="com defeito"):
        await media.load(obs, source.uuid, video["quebrado.mp4"])
    with pytest.raises(media.BadVideo, match="sumiu"):
        await media.load(obs, source.uuid, video["bom.mp4"].with_name("nenhum.mp4"))
    assert await media.load(obs, source.uuid, video["outro.mp4"]) == 6.0
    assert sim.on_screen == "CAM FRENTE"
    await obs.call("SetCurrentProgramScene", sceneName="VÍDEO")

    async def playing():
        return (await media.playback(obs, source.uuid)).playing

    await eventually(playing)
    now = await media.playback(obs, source.uuid)
    assert now.duration_s == 6.0 and 5 < now.left_s <= 6
    assert sim.flashes == []
