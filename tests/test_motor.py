"""Motor da automação contra o OBS de mentira: do corte de entrada à volta para a câmera, inclusive quando dá errado."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from PIL import Image

from app import control, settings_store
from app.auth.permissions import SYSTEM_PRINCIPAL
from app.automation import content
from app.automation.airing import Step
from app.automation.engine import Mode, PreconditionFailed
from app.db.models import AuditLog, DisplayLog, NewsItem, Sponsor
from app.db.session import db_session
from app.obs import scenes
from app.services import Services
from app.settings_store import RolesConfig, TransitionConfig
from app.sponsors import service as sponsors
from app.timeutil import local_tz, now_utc
from tests.conftest import Gate, configure, eventually

RADIO = "Áudio da mesa"


@pytest.fixture
def engine(services):
    services.engine.airing.sleep = Gate()
    return services.engine


@pytest.fixture
def sim(simulator):
    return simulator.sim


def add_news(title: str = "Nova ponte é inaugurada", minutes_ago: int = 5) -> int:
    with db_session() as session:
        item = NewsItem(guid=title, title=title, link="https://portal.exemplo.test/n", image_url="https://img.test/a.jpg",
                        published_at=now_utc() - timedelta(minutes=minutes_ago))
        session.add(item)
        session.flush()
        return item.id


def add_file(path: Path, kind: str, name: str, **data) -> Sponsor:
    sponsor = sponsors.create_sponsor({"name": name, **data})
    with db_session() as session:
        row = session.get(Sponsor, sponsor.id)
        row.file_path, row.file_kind = str(path), kind
        return row


@pytest.fixture
def add_video(sim, tmp_path):
    def add(name: str, seconds: float | None = 0.8) -> Sponsor:
        """Patrocinador com vídeo. `seconds=None`: arquivo com defeito."""
        path = tmp_path / f"{name}.mp4"
        path.write_bytes(b"video")
        sim.videos[str(path)] = seconds
        return add_file(path, "video", name)

    return add


def displays() -> list[tuple[str, str, str]]:
    with db_session() as session:
        return [(d.kind, d.item_title, d.result) for d in session.query(DisplayLog).order_by(DisplayLog.id)]


def last_display() -> DisplayLog:
    with db_session() as session:
        return session.query(DisplayLog).order_by(DisplayLog.id.desc()).first()


def actions() -> list[str]:
    with db_session() as session:
        return [a.action for a in session.query(AuditLog).order_by(AuditLog.id)]


async def on_air(engine) -> None:
    await eventually(lambda: engine.airing.sleep.waiting)


async def finished(engine) -> None:
    await eventually(lambda: engine.current is None and not engine.busy)


def gc_state(sim) -> dict:
    return json.loads(sim.vendor_events[-1]["event_data"]["estado"])


def assert_all_given_back(sim, scene: str = "CAM FRENTE") -> None:
    """Câmera no ar, transição do operador de volta e nada por desfazer."""
    assert (sim.on_screen, sim.transition, sim.duration_ms) == (scene, "Cortar", 300)
    assert nothing_to_undo()


def nothing_to_undo() -> bool:
    return not settings_store.get_raw(settings_store.KEY_INSERTION)


# ------------------------------------------------------------- caminho normal
async def test_noticia_do_comeco_ao_fim(engine, sim):
    news_id = add_news()
    sim.sound_log.clear()
    assert "vai entrar" in engine.insert_news_now()
    await on_air(engine)
    assert sim.on_screen == "NOTICIA AUTO"
    fields = parse_qs(urlparse(sim.input("NOTICIA AUTO (arte)").settings["url"]).query)
    assert fields["titulo"] == ["NOVA PONTE É INAUGURADA"]
    assert fields["imagem"][0].startswith("file:///")
    assert "Webcam da frente" in sim.shown_names()  # a câmera na janelinha
    assert gc_state(sim)["insercao"] is True  # o cartão do programa sai da frente
    engine.airing.sleep.release()
    await finished(engine)
    assert_all_given_back(sim)
    assert gc_state(sim)["insercao"] is False
    assert all(RADIO in sounding for sounding in sim.sound_log)  # o som da rádio não parou em momento nenhum
    row = last_display()
    assert (row.kind, row.result, row.trigger, row.item_title) == ("noticia", "exibido", "manual", "NOVA PONTE É INAUGURADA")
    assert row.duration_s is not None
    with db_session() as session:
        assert session.get(NewsItem, news_id).show_count == 1
    assert engine.mode == Mode.DESLIGADO  # pedir uma notícia não liga a automação


async def test_video_do_patrocinador_toca_mudo_e_volta_antes_do_fim(engine, sim, add_video, monkeypatch):
    monkeypatch.setattr("app.automation.airing.VIDEO_END_MARGIN_S", 0.5)
    sponsor = add_video("Mercado Exemplo", 1.2)
    sim.sound_log.clear()
    engine.insert_sponsor_now()
    await eventually(lambda: sim.on_screen == "PATROCINIO AUTO" and sim.running is None)
    assert "PATROCINIO AUTO (vídeo)" in sim.shown_names()
    playing = []
    sim.once("SceneTransitionStarted", lambda: playing.append(sim.input("PATROCINIO AUTO (vídeo)").media))
    await finished(engine)
    assert playing == ["PLAYING"]  # o esmaecer da volta é sobre o vídeo andando
    assert_all_given_back(sim)
    assert all(sounding == {RADIO} for sounding in sim.sound_log)
    assert sim.flashes == []  # nenhum quadro antigo na entrada
    row = last_display()
    assert (row.result, row.sponsor_name) == ("exibido", "Mercado Exemplo")
    assert 0.3 <= row.duration_s <= 1.2
    assert sponsors.get_sponsor(sponsor.id).show_count == 1


async def test_som_do_video_pode_ser_liberado(engine, sim, add_video):
    configure(patrocinador_sem_som=False)
    add_video("Mercado Exemplo", 0.8)
    sim.sound_log.clear()
    engine.insert_sponsor_now()
    await finished(engine)
    assert any("PATROCINIO AUTO (vídeo)" in sounding for sounding in sim.sound_log)
    assert all(RADIO in sounding for sounding in sim.sound_log)


async def test_imagem_e_card(engine, sim, tmp_path):
    picture = tmp_path / "arte.png"
    Image.new("RGB", (192, 108), "red").save(picture)
    add_file(picture, "imagem", "Ótica Exemplo", duration_s=4)
    sponsors.create_sponsor({"name": "Padaria Exemplo", "material_type": "card", "phrase": "Pão quente às 17h",
                             "phone": "(66) 3500-0000", "instagram": "@padaria"})
    engine.airing.sleep.release()
    for _ in range(2):
        engine.insert_sponsor_now()
        await finished(engine)
        assert_all_given_back(sim)
    assert displays() == [("patrocinador", "Ótica Exemplo", "exibido"), ("patrocinador", "Padaria Exemplo", "exibido")]
    assert sim.input("PATROCINIO AUTO (imagem)").settings["file"] == str(picture)
    fields = parse_qs(urlparse(sim.input("PATROCINIO CARD (arte)").settings["url"]).query)
    assert (fields["nome"], fields["frase"]) == (["Padaria Exemplo"], ["Pão quente às 17h"])


async def test_volta_para_a_camera_que_estava_no_ar(engine, services, sim, simulator):
    add_news()
    await services.switcher.cut(services.obs.state.scene_by_name("CAM LADO"), TransitionConfig(tipo="cut"))
    engine.insert_news_now()
    await on_air(engine)
    assert "Webcam do lado" in sim.shown_names() and "Webcam da frente" not in sim.shown_names()
    engine.airing.sleep.release()
    await finished(engine)
    assert_all_given_back(sim, "CAM LADO")


async def test_so_entra_com_uma_camera_no_ar(engine, services, sim, simulator):
    simulator.run(lambda: sim.cut(sim.add_scene("VINHETA").uuid))
    await eventually(lambda: services.obs.state.program.name == "VINHETA")
    with pytest.raises(PreconditionFailed, match="não é uma câmera"):
        engine.insert_news_now()
    with pytest.raises(PreconditionFailed, match="nenhum patrocinador"):
        engine.insert_sponsor_now()


# ----------------------------------------------------------- cena do operador
@pytest.fixture
def operator_scene(sim, simulator):
    """Cena do operador com um vídeo com som, sem o som da rádio."""
    def build() -> None:
        scene = sim.add_scene("ANUNCIO DO OPERADOR")
        sim.videos["C:/anuncio.mp4"] = 0.8
        sim.add_input("Vídeo do anúncio", "ffmpeg_source", scene, local_file="C:/anuncio.mp4")

    simulator.run(build)
    return sim.scene("ANUNCIO DO OPERADOR")


async def test_cena_sem_o_som_da_radio_nao_vai_ao_ar(engine, services, sim, operator_scene):
    await eventually(lambda: services.obs.state.scene_by_name("ANUNCIO DO OPERADOR"))
    sponsor = sponsors.create_sponsor({"name": "Loja Exemplo", "material_type": "cena", "scene_name": "ANUNCIO DO OPERADOR"})
    engine.insert_sponsor_now(sponsor.id)
    await finished(engine)
    assert "ANUNCIO DO OPERADOR" not in sim.picture_log
    assert last_display().result == "falhou"
    assert "sem o som da rádio" in sponsors.get_sponsor(sponsor.id).last_failure


async def test_cena_do_operador_entra_muda_e_volta_com_o_som_que_tinha(engine, services, sim, simulator, operator_scene):
    simulator.run(lambda: sim.add_item(operator_scene, sim.input(RADIO).uuid))
    await eventually(lambda: services.obs.state.scene_by_name("ANUNCIO DO OPERADOR"))
    sponsor = sponsors.create_sponsor({"name": "Loja Exemplo", "material_type": "cena", "scene_name": "ANUNCIO DO OPERADOR"})
    sim.sound_log.clear()
    engine.insert_sponsor_now(sponsor.id)
    await eventually(lambda: sim.on_screen == "ANUNCIO DO OPERADOR")
    assert sim.input("Vídeo do anúncio").muted is True
    await finished(engine)
    assert_all_given_back(sim)
    assert last_display().result == "exibido"
    assert sim.input("Vídeo do anúncio").muted is False
    assert all("Vídeo do anúncio" not in sounding for sounding in sim.sound_log[:-1])
    assert sponsors.get_sponsor(sponsor.id).scene_uuid == operator_scene.uuid


# --------------------------------------------------------- material com defeito
async def test_video_com_defeito_nao_segura_a_fila(engine, sim, add_video):
    broken, good = add_video("Com Defeito", None), add_video("Bom", 0.8)
    engine.insert_sponsor_now()
    await finished(engine)
    assert displays() == [("patrocinador", "Com Defeito", "falhou"), ("patrocinador", "Bom", "exibido")]
    aside = sponsors.get_sponsor(broken.id)
    assert "defeito" in aside.last_failure and aside.aside_until > now_utc() + timedelta(minutes=50)
    assert engine.status()["patrocinadores_com_defeito"] == {"Com Defeito": aside.last_failure}
    assert sponsors.next_in_rotation().id == good.id  # o próximo não é o que está de lado
    sponsors.try_again(broken.id)
    assert sponsors.next_in_rotation().id == broken.id


async def test_video_que_para_no_ar_volta_na_hora(engine, sim, monkeypatch, add_video):
    sponsor = add_video("Mercado Exemplo", 0.8)
    load = content.media.load

    async def then_breaks(obs, source, path):
        seconds = await load(obs, source, path)
        sim.videos[str(path)] = None
        return seconds

    monkeypatch.setattr(content.media, "load", then_breaks)
    monkeypatch.setattr("app.automation.airing.VIDEO_START_S", 0.3)
    engine.insert_sponsor_now(sponsor.id)
    await finished(engine)
    assert_all_given_back(sim)
    assert (last_display().result, last_display().reason) == ("falhou", "o vídeo não começou a tocar no ar")
    assert sponsors.get_sponsor(sponsor.id).last_failure
    assert "Mercado Exemplo" in engine.status()["ultimo_erro"]


async def test_todos_com_defeito_explica(engine, sim, add_video):
    add_video("Um", None)
    engine.insert_sponsor_now()
    await finished(engine)
    with pytest.raises(PreconditionFailed, match="com defeito no material: Um"):
        engine.insert_sponsor_now()


# --------------------------------------------------------- alguém mexe no meio
async def test_corte_no_obs_durante_a_insercao_pausa_e_respeita(engine, services, sim, simulator):
    add_news()
    engine.turn_on(SYSTEM_PRINCIPAL)
    engine.insert_news_now()
    await on_air(engine)
    simulator.run(lambda: sim.cut(sim.scene("CAM LADO").uuid))
    await finished(engine)
    assert_all_given_back(sim, "CAM LADO")
    assert engine.mode == Mode.PAUSADO_MANUAL
    assert last_display().result == "interrompido" and "CAM LADO" in last_display().reason
    assert "pausa_intervencao_manual" in actions()


async def test_corte_pelo_painel_encerra_a_insercao_sem_pausar(engine, services, sim):
    add_news()
    engine.turn_on(SYSTEM_PRINCIPAL)
    engine.insert_news_now()
    await on_air(engine)
    await services.switcher.cut(services.obs.state.scene_by_name("CAM LADO"), TransitionConfig(tipo="cut"))
    await finished(engine)
    assert_all_given_back(sim, "CAM LADO")
    assert engine.mode == Mode.LIGADO
    assert last_display().result == "interrompido"


@pytest.mark.parametrize("studio", [False, True])
async def test_corte_do_operador_no_meio_da_entrada(engine, services, sim, simulator, studio):
    add_news()
    if studio:
        simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": True}))
    lado = sim.scene("CAM LADO").uuid
    sim.once("SceneTransitionStarted", lambda: sim.cut(lado))
    engine.insert_news_now()
    await finished(engine)
    await eventually(lambda: sim.running is None)
    assert_all_given_back(sim, "CAM LADO")
    assert last_display().result == "interrompido"


@pytest.fixture
async def studio_news(engine, services, sim, simulator):
    """Modo estúdio com uma notícia no ar. Antes dela, CAM FRENTE no ar e CAM LADO esperando no preview."""
    add_news()
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": True}))
    sim.preview = sim.scene("CAM LADO").uuid
    engine.insert_news_now()
    await on_air(engine)
    assert monitors(sim) == ("NOTICIA AUTO", "CAM LADO")


def monitors(sim) -> tuple[str, str]:
    """As duas telas do modo estúdio: o que está no ar e o preview."""
    return sim.on_screen, sim.scenes[sim.preview].name


@pytest.mark.parametrize(("how", "expected"), [
    ("botão Transição", ("CAM LADO", "CAM FRENTE")),
    ("painel", ("CAM LADO", "CAM FRENTE")),
    ("atalho", ("ANUNCIO DO OPERADOR", "CAM FRENTE")),
    ("atalho para a câmera de antes", ("CAM FRENTE", "CAM LADO")),
])
async def test_quem_corta_no_modo_estudio_nao_fica_com_a_insercao_no_preview(
        engine, services, sim, simulator, studio_news, operator_scene, how, expected):
    """O OBS joga no preview a cena que saiu do ar. Se ficasse a notícia, o próximo clique em Transição a traria de volta."""
    match how:
        case "botão Transição":
            simulator.run(lambda: sim.cut(sim.preview))
        case "painel":
            await services.switcher.cut(services.obs.state.scene_by_name("CAM LADO"), None)
        case "atalho":
            simulator.run(lambda: sim.cut(operator_scene.uuid))
        case _:
            simulator.run(lambda: sim.cut(sim.scene("CAM FRENTE").uuid))
    await finished(engine)
    assert last_display().result == "interrompido"
    assert monitors(sim) == expected


async def test_preview_que_o_operador_escolhe_depois_de_cortar_fica(engine, sim, simulator, studio_news, operator_scene):
    original = sim._set_preview

    def swap_and_choose(scene: str) -> None:  # o OBS troca, e o operador clica em outra cena logo em seguida
        sim._set_preview = original
        original(scene)
        original(operator_scene.uuid)

    sim._set_preview = swap_and_choose
    simulator.run(lambda: sim.cut(sim.preview))
    await finished(engine)
    assert monitors(sim) == ("CAM LADO", "ANUNCIO DO OPERADOR")


@pytest.mark.parametrize("instant", [False, True])
async def test_clique_duplo_no_botao_transicao_nao_traz_a_insercao_de_volta(engine, sim, simulator, studio_news, instant):
    lado = sim.preview

    def click_again() -> None:
        sim.cut(sim.preview)
        if instant:  # a inserção passa pelo preview tão rápido que ninguém a vê lá
            sim._set_preview(lado)

    sim.once("CurrentPreviewSceneChanged", click_again)
    simulator.run(lambda: sim.cut(lado))
    await finished(engine)
    assert "NOTICIA AUTO" not in monitors(sim)


async def test_insercao_que_ja_estava_no_preview_sai_dele_no_fim(engine, sim, studio_news):
    sim.preview = sim.scene("NOTICIA AUTO").uuid  # o operador clicou nela para ver
    engine.airing.sleep.release()
    await finished(engine)
    assert last_display().result == "exibido"
    assert monitors(sim) == ("CAM FRENTE", "CAM LADO")


async def test_modo_estudio_ligado_no_meio_da_insercao(engine, sim, simulator):
    """Ao ligar o modo estúdio, o OBS põe no preview a mesma cena do ar: a da inserção."""
    add_news()
    engine.insert_news_now()
    await on_air(engine)
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": True}))
    assert monitors(sim) == ("NOTICIA AUTO", "NOTICIA AUTO")
    engine.airing.sleep.release()
    await finished(engine)
    assert monitors(sim) == ("CAM FRENTE", "CAM FRENTE")


async def test_corte_com_o_servico_fora_do_ar_tambem_limpa_o_preview(engine, services, env, sim, simulator, studio_news):
    engine._insertion.cancel()  # morte súbita: nada é desfeito
    await asyncio.wait({engine._insertion})
    engine._loop_task.cancel()
    await services.obs.stop()
    simulator.run(lambda: sim.cut(sim.preview))
    await eventually(lambda: monitors(sim) == ("CAM LADO", "NOTICIA AUTO"))

    reborn = Services(env, news_transport=httpx.MockTransport(lambda _r: httpx.Response(503)))
    await reborn.start()
    await eventually(nothing_to_undo)
    assert monitors(sim) == ("CAM LADO", "CAM FRENTE")
    await reborn.stop()


@pytest.mark.parametrize("studio", [False, True])
@pytest.mark.parametrize("moment", ["r_GetSceneSceneTransitionOverride", "r_SetCurrentSceneTransitionDuration"])
async def test_corte_no_ultimo_instante_antes_da_entrada(engine, sim, simulator, moment, studio):
    """O operador corta enquanto o sistema se prepara para cortar: a imagem tem de ficar na cena dele."""
    add_news()
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": studio}))
    original, lado = getattr(sim, moment), sim.scene("CAM LADO").uuid

    def cut_first(data):
        setattr(sim, moment, original)
        sim.cut(lado)
        return original(data)

    setattr(sim, moment, cut_first)
    engine.insert_news_now()
    await finished(engine)
    await eventually(lambda: sim.running is None)
    assert_all_given_back(sim, "CAM LADO")
    assert last_display().result == "interrompido"


@pytest.mark.parametrize("studio", [False, True], ids=["normal", "estúdio"])
@pytest.mark.parametrize("instant", ["no começo", "no fim"])
@pytest.mark.parametrize("moment", ["entrada", "volta"])
async def test_operador_corta_junto_com_o_sistema_e_muda_de_ideia(engine, sim, simulator, moment, instant, studio):
    """Ele corta no instante em que o sistema ia cortar e, durante o nosso esmaecer, escolhe outra cena: vale a última."""
    add_news()
    simulator.run(lambda: sim.add_scene("INTERVALO"))
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": studio}))
    if moment == "volta":
        engine.insert_news_now()
        await on_air(engine)
    original = sim.r_SetCurrentSceneTransitionDuration

    def change_mind() -> None:
        sim.cut(sim.scene("INTERVALO").uuid)

    def cut_first(data):
        sim.r_SetCurrentSceneTransitionDuration = original
        sim.cut(sim.scene("CAM LADO").uuid)
        sim.later(0.01, change_mind if instant == "no começo" else lambda: sim.once("SceneTransitionVideoEnded", change_mind))
        return original(data)

    sim.r_SetCurrentSceneTransitionDuration = cut_first
    if moment == "entrada":
        engine.insert_news_now()
    engine.airing.sleep.release()
    await finished(engine)
    await eventually(lambda: sim.running is None)
    assert_all_given_back(sim, "INTERVALO")
    assert sim.scenes[sim.program].name == "INTERVALO"


async def test_corte_na_hora_da_volta_fica_com_o_operador(engine, services, sim):
    add_news()
    simulator_cut = sim.scene("CAM LADO").uuid
    engine.insert_news_now()
    await on_air(engine)
    sim.once("SceneTransitionStarted", lambda: sim.cut(simulator_cut))
    engine.airing.sleep.release()
    await finished(engine)
    await eventually(lambda: sim.running is None)
    assert_all_given_back(sim, "CAM LADO")
    assert last_display().result == "exibido"  # ficou no ar o tempo todo


async def test_corte_do_operador_quando_o_tempo_ja_tinha_acabado(engine, sim, tmp_path):
    """O patrocinador passou inteiro, e o operador cortou enquanto o sistema se preparava para voltar: conta como exibido."""
    picture = tmp_path / "arte.png"
    Image.new("RGB", (192, 108), "red").save(picture)
    sponsor = add_file(picture, "imagem", "Ótica Exemplo", duration_s=4)
    engine.turn_on(SYSTEM_PRINCIPAL)
    engine.insert_sponsor_now(sponsor.id)
    await on_air(engine)
    original, lado = sim.r_GetSceneSceneTransitionOverride, sim.scene("CAM LADO").uuid

    def cut_first(data):
        sim.r_GetSceneSceneTransitionOverride = original
        sim.cut(lado)
        return original(data)

    sim.r_GetSceneSceneTransitionOverride = cut_first
    engine.airing.sleep.release()
    await finished(engine)
    assert_all_given_back(sim, "CAM LADO")
    row = last_display()
    assert (row.result, row.duration_s is not None, sponsors.get_sponsor(sponsor.id).show_count) == ("exibido", True, 1)
    assert engine.mode == Mode.PAUSADO_MANUAL


async def test_som_que_a_insercao_emudeceu_volta_antes_de_arrumar_o_preview(
        engine, services, sim, simulator, operator_scene):
    """O microfone do repórter está na CAM LADO e na cena do patrocinador. Quem corta para lá não pode ficar sem ele."""
    def build() -> None:
        sim.add_item(operator_scene, sim.input(RADIO).uuid)
        sim.add_item(operator_scene, sim.add_input("Mic do repórter", "wasapi_input_capture", sim.scene("CAM LADO")).uuid)
        sim.input("Vídeo do anúncio").settings["looping"] = True
        sim.r_SetStudioModeEnabled({"studioModeEnabled": True})

    simulator.run(build)
    await eventually(lambda: services.obs.state.source_by_name("Mic do repórter"))
    sponsor = sponsors.create_sponsor({"name": "Loja Exemplo", "material_type": "cena", "scene_name": "ANUNCIO DO OPERADOR"})
    engine.insert_sponsor_now(sponsor.id)
    await on_air(engine)
    assert sim.input("Mic do repórter").muted is True
    sim.requests.clear()
    simulator.run(lambda: sim.cut(sim.scene("CAM LADO").uuid))
    await finished(engine)
    done = [name for name, _ in sim.requests if name in ("SetInputMute", "SetCurrentPreviewScene")]
    assert done == ["SetInputMute", "SetInputMute", "SetCurrentPreviewScene"]


async def test_panico(engine, services, sim, simulator):
    add_news()
    sim.streaming = True
    await services.switcher.cut(services.obs.state.scene_by_name("CAM LADO"), TransitionConfig(tipo="cut"))
    engine.turn_on(SYSTEM_PRINCIPAL)
    engine.insert_news_now()
    await on_air(engine)
    sim.picture_log.clear()
    text = await engine.panic(SYSTEM_PRINCIPAL)
    assert "NÃO foi parada" in text
    assert_all_given_back(sim, "CAM FRENTE")  # a câmera padrão, não a que estava antes
    assert sim.picture_log == ["CAM FRENTE"]  # direto, sem passar por outra
    assert (engine.mode, sim.streaming) == (Mode.DESLIGADO, True)
    assert last_display().reason == "botão de pânico"


async def test_panico_com_o_obs_fechado_diz_o_que_houve(engine, services, simulator):
    engine.turn_on(SYSTEM_PRINCIPAL)
    await asyncio.to_thread(simulator.close)
    await eventually(lambda: not services.obs.state.connected)
    text = await engine.panic(SYSTEM_PRINCIPAL)
    assert "com problema" in text and "OBS" in text
    assert engine.mode == Mode.DESLIGADO
    simulator.open()


# ----------------------------------------------------- paradas, quedas e volta
async def test_parar_o_servico_volta_para_a_camera(engine, services, sim):
    add_news()
    engine.insert_news_now()
    await on_air(engine)
    await services.stop()
    assert_all_given_back(sim)
    assert last_display().reason == "o serviço foi encerrado"


async def test_queda_do_servico_no_meio_da_insercao(engine, services, env, sim, simulator, operator_scene):
    """O serviço morre sem aviso com a inserção no ar. Ao voltar, desfaz tudo o que ficou para trás."""
    simulator.run(lambda: sim.add_item(operator_scene, sim.input(RADIO).uuid))
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": True}))
    lado = sim.preview = sim.scene("CAM LADO").uuid
    sim.input("Vídeo do anúncio").settings["looping"] = True
    await eventually(lambda: services.obs.state.scene_by_name("ANUNCIO DO OPERADOR"))
    sponsor = sponsors.create_sponsor({"name": "Loja Exemplo", "material_type": "cena", "scene_name": "ANUNCIO DO OPERADOR"})
    engine.insert_sponsor_now(sponsor.id)
    await on_air(engine)
    engine._insertion.cancel()  # morte súbita: nada é desfeito
    await asyncio.wait({engine._insertion})
    engine._loop_task.cancel()
    await services.obs.stop()
    # e o corte de saída tinha acabado de começar: a transição e o preview do operador não tinham voltado
    (mark,) = settings_store.get_raw(settings_store.KEY_INSERTION)
    assert mark["target"] == operator_scene.uuid
    mark["setup"] = {"transition": "Cortar", "duration_ms": 300, "ours": "Esmaecer", "ours_ms": 60, "override": {}, "preview": lado}
    settings_store.set_raw(settings_store.KEY_INSERTION, [mark])
    sim.transition, sim.duration_ms, sim.preview = "Esmaecer", 60, operator_scene.uuid

    reborn = Services(env, news_transport=httpx.MockTransport(lambda _r: httpx.Response(503)))
    await reborn.start()
    await eventually(nothing_to_undo)
    assert_all_given_back(sim)
    assert sim.preview == lado
    assert sim.input("Vídeo do anúncio").muted is False
    await eventually(lambda: "recuperacao_apos_queda" in actions())
    assert reborn.engine.mode == Mode.DESLIGADO
    await reborn.stop()


async def test_obs_fecha_no_meio_e_a_volta_e_automatica(engine, services, sim, simulator, monkeypatch):
    add_news()
    engine.insert_news_now()
    await on_air(engine)
    await asyncio.to_thread(simulator.close)
    await eventually(lambda: not services.obs.state.connected)
    engine.airing.sleep.release()
    await finished(engine)
    assert engine.status()["estado"] == "ERRO"
    assert last_display().result == "falhou"
    with pytest.raises(PreconditionFailed):
        engine.insert_news_now()
    simulator.open()
    await eventually(nothing_to_undo)
    assert_all_given_back(sim)
    await eventually(lambda: engine.status()["estado"] == "DESLIGADO")


async def test_sem_camera_para_voltar_continua_tentando(engine, services, sim, simulator, monkeypatch):
    monkeypatch.setattr("app.automation.engine.RECOVERY_EVERY_S", 0.05)
    add_news()
    engine.insert_news_now()
    await on_air(engine)
    roles = settings_store.roles()
    settings_store.save(settings_store.KEY_ROLES, RolesConfig())
    simulator.run(lambda: sim.r_RemoveScene({"sceneName": "CAM FRENTE"}))
    engine._abort("teste")
    await finished(engine)
    assert "escolha as câmeras" in engine.status()["estado_texto"]
    roles.camera_padrao = roles.cameras[1]
    settings_store.save(settings_store.KEY_ROLES, roles)
    await eventually(nothing_to_undo)
    assert_all_given_back(sim, "CAM LADO")


async def test_camera_padrao_apagada_com_outra_no_obs(engine, sim, simulator):
    """Apagaram a câmera de onde a notícia saiu, que é também a padrão. A outra serve, inclusive para o pânico."""
    add_news()
    engine.insert_news_now()
    await on_air(engine)
    simulator.run(lambda: sim.r_RemoveScene({"sceneName": "CAM FRENTE"}))
    engine.airing.sleep.release()
    await finished(engine)
    assert_all_given_back(sim, "CAM LADO")
    simulator.run(lambda: sim.cut(sim.scene("GC").uuid))
    text = await engine.panic(SYSTEM_PRINCIPAL)
    assert "problema" not in text and sim.on_screen == "CAM LADO"
    engine.insert_news_now()  # e a automação não para por causa disso
    await finished(engine)
    assert last_display().result == "exibido"


# ---------------------------------------- outra coleção de cenas, cena apagada
@pytest.fixture
def open_collection(services, sim, simulator):
    """Abre uma coleção de cenas no OBS e espera o sistema perceber."""
    async def opened(name: str) -> None:
        simulator.run(lambda: sim.open_collection(name))
        await eventually(lambda: services.obs.state.collection == name)

    return opened


@pytest.mark.parametrize("studio", [False, True])
async def test_colecao_trocada_com_a_insercao_no_ar(engine, sim, simulator, open_collection, studio):
    """O OBS guarda a coleção com a notícia no ar, e é ela que aparece na volta: só aí dá para tirar."""
    add_news()
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": studio}))
    engine.turn_on(SYSTEM_PRINCIPAL)
    engine.insert_news_now()
    await on_air(engine)
    sim.requests.clear()
    await open_collection("Evento")
    await finished(engine)
    assert (last_display().result, engine.status()["estado"]) == ("interrompido", "PAUSADO_MANUAL")
    assert "Evento" in last_display().reason
    assert {name for name, _ in sim.requests if not name.startswith("Get")} <= {"CallVendorRequest"}
    assert gc_state(sim)["insercao"] is False  # o cartão do programa vale também nesta coleção
    await open_collection("Rádio")
    await eventually(nothing_to_undo)
    assert_all_given_back(sim)
    assert not studio or monitors(sim) == ("CAM FRENTE", "CAM FRENTE")


async def test_colecao_trocada_com_a_cena_do_operador_no_ar_devolve_o_som(
        engine, services, sim, simulator, operator_scene, open_collection):
    simulator.run(lambda: sim.add_item(operator_scene, sim.input(RADIO).uuid))
    sim.input("Vídeo do anúncio").settings["looping"] = True
    await eventually(lambda: services.obs.state.scene_by_name("ANUNCIO DO OPERADOR"))
    sponsor = sponsors.create_sponsor({"name": "Loja Exemplo", "material_type": "cena", "scene_name": "ANUNCIO DO OPERADOR"})
    engine.insert_sponsor_now(sponsor.id)
    await on_air(engine)
    await open_collection("Evento")
    await finished(engine)
    await open_collection("Rádio")
    await eventually(nothing_to_undo)
    assert_all_given_back(sim)
    assert sim.input("Vídeo do anúncio").muted is False


@pytest.mark.parametrize("moment", ["entrada", "volta"])
async def test_colecao_trocada_no_meio_de_um_corte(engine, services, sim, open_collection, moment):
    """A transição do operador é da coleção que fechou: volta nela, e não na que abriu."""
    add_news()
    if moment == "volta":
        engine.insert_news_now()
        await on_air(engine)
        sim.once("SceneTransitionStarted", lambda: sim.open_collection("Evento"))
        engine.airing.sleep.release()
    else:
        sim.once("SceneTransitionStarted", lambda: sim.open_collection("Evento"))
        engine.insert_news_now()
    await finished(engine)
    assert (sim.collection, sim.on_screen, sim.transition, sim.duration_ms) == ("Evento", "Cena", "Esmaecer", 300)
    assert not services.obs.in_transition  # o OBS não avisa o fim da transição que morreu com a coleção
    await open_collection("Rádio")
    await eventually(nothing_to_undo)
    assert_all_given_back(sim)


async def test_o_que_ficou_noutra_colecao_nao_segura_esta(engine, services, sim, simulator, open_collection):
    add_news()
    engine.insert_news_now()
    await on_air(engine)
    await open_collection("Evento")
    await finished(engine)

    def build() -> None:
        for name in ("CAM FRENTE", "CAM LADO"):
            sim.add_input(f"Webcam da {name}", "dshow_input", sim.add_scene(name))
        sim.cut(sim.scene("CAM LADO").uuid)

    simulator.run(build)
    await scenes.prepare(services.obs)
    await eventually(lambda: sim.running is None)
    await services.obs.refresh()
    engine.airing.sleep.release()
    engine.insert_news_now()
    await finished(engine)
    assert (last_display().result, sim.on_screen) == ("exibido", "CAM LADO")
    await open_collection("Rádio")
    await eventually(nothing_to_undo)
    assert_all_given_back(sim)


async def reopen(how: str, sim, simulator, services, open_collection, change=lambda: None) -> None:
    """O sistema fica um instante sem ver a coleção: outra foi aberta, ou o OBS fechou. `change` acontece nesse meio-tempo."""
    if how == "coleção":
        await open_collection("Evento")
        change()
        await open_collection("Rádio")
    else:
        await asyncio.to_thread(simulator.close)
        await eventually(lambda: not services.obs.state.connected)
        change()
        simulator.open()
        await eventually(lambda: services.obs.state.connected)


@pytest.mark.parametrize("how", ["coleção", "conexão"])
async def test_obs_que_abre_com_uma_noticia_velha_no_ar(engine, services, sim, simulator, open_collection, how):
    """Sem nada anotado (o banco foi restaurado, por exemplo), a cena do sistema no ar é sobra: volta para a câmera."""
    news = sim.scene("NOTICIA AUTO").uuid

    def left_over() -> None:
        if how == "coleção":
            sim._closed["Rádio"]["program"] = news
        else:
            simulator.run(lambda: sim.cut(news))

    await reopen(how, sim, simulator, services, open_collection, left_over)
    await eventually(lambda: sim.on_screen == "CAM FRENTE")
    await eventually(nothing_to_undo)
    assert_all_given_back(sim)
    assert any("NOTICIA AUTO" in event.text for event in engine.events)


@pytest.mark.parametrize("how", ["coleção", "conexão"])
async def test_cena_do_sistema_que_alguem_pos_no_ar_fica(engine, services, sim, simulator, open_collection, how):
    news = sim.scene("NOTICIA AUTO").uuid
    simulator.run(lambda: sim.cut(news))
    await eventually(lambda: services.obs.state.program.uuid == news)
    await engine.tick()
    await reopen(how, sim, simulator, services, open_collection)
    await engine.tick()
    assert sim.on_screen == "NOTICIA AUTO"


async def test_cena_do_sistema_posta_no_ar_logo_depois_de_conectar_fica(engine, services, sim, simulator, open_collection):
    engine._loop_task.cancel()  # o agendador ainda não olhou
    await reopen("conexão", sim, simulator, services, open_collection)
    simulator.run(lambda: sim.cut(sim.scene("NOTICIA AUTO").uuid))
    await eventually(lambda: services.obs.state.program.name == "NOTICIA AUTO")
    await engine.tick()
    assert sim.on_screen == "NOTICIA AUTO"


def put_below(sim, scene: str, neighbour: str) -> None:
    """Põe `neighbour` logo abaixo de `scene` na lista de cenas do OBS."""
    order = [s for s in sim.scenes.values() if s.name != neighbour]
    order.insert(order.index(sim.scene(scene)) + 1, sim.scene(neighbour))
    sim.scenes = {s.uuid: s for s in order}


@pytest.fixture
def insertion(engine, sim, simulator, add_video):
    """Prepara a inserção que usa a cena, com `neighbour` logo abaixo dela no OBS. Devolve como pôr no ar e como apagar."""
    def arrange(scene: str, neighbour: str, *, studio: bool, in_window: bool):
        simulator.run(lambda: put_below(sim, scene, neighbour))
        simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": studio}))
        sim.preview = sim.scene("CAM LADO").uuid if studio else ""
        if scene == "NOTICIA AUTO":
            add_news()
            insert = engine.insert_news_now
        elif scene == "PATROCINIO AUTO":
            insert = partial(engine.insert_sponsor_now, add_video("Mercado Exemplo", 5).id)
        else:
            card = sponsors.create_sponsor({"name": "Padaria Exemplo", "material_type": "card"})
            insert = partial(engine.insert_sponsor_now, card.id)

        def remove() -> None:
            if studio and in_window:  # para apagar, a pessoa clica na cena, e o OBS a põe no preview
                sim.preview = sim.scene(scene).uuid
            sim.remove_scene(sim.scene(scene), in_window=in_window)

        return insert, remove

    return arrange


@pytest.mark.parametrize("in_window", [False, True], ids=["pedido", "janela"])
@pytest.mark.parametrize("studio", [False, True], ids=["normal", "estúdio"])
@pytest.mark.parametrize(("scene", "neighbour"), [("NOTICIA AUTO", "GC"), ("NOTICIA AUTO", "PATROCINIO AUTO"),
                                                  ("PATROCINIO AUTO", "GC"), ("PATROCINIO CARD", "GC")])
async def test_cena_da_insercao_apagada_no_ar(engine, sim, simulator, insertion, scene, neighbour, studio, in_window):
    """O OBS põe no ar a vizinha da lista. Uma cena do sistema ali não foi escolha de ninguém: o GC é um fundo preto, e
    PATROCINIO AUTO é um anúncio velho. No modo estúdio, a imagem apagada continua na tela."""
    insert, remove = insertion(scene, neighbour, studio=studio, in_window=in_window)
    insert()
    await eventually(lambda: engine.airing.step == Step.NO_AR)
    simulator.run(remove)
    await finished(engine)
    assert_all_given_back(sim)
    assert last_display().result == "interrompido"
    assert not studio or monitors(sim) == ("CAM FRENTE", "CAM LADO")


@pytest.mark.parametrize("in_window", [False, True], ids=["pedido", "janela"])
@pytest.mark.parametrize("studio", [False, True], ids=["normal", "estúdio"])
@pytest.mark.parametrize("moment", ["entrada", "volta"])
@pytest.mark.parametrize("scene", ["NOTICIA AUTO", "PATROCINIO CARD"])
async def test_cena_da_insercao_apagada_no_meio_do_esmaecer(engine, sim, insertion, scene, moment, studio, in_window):
    """Na entrada o OBS corta o esmaecer e põe a vizinha no ar; no modo estúdio ele vai até o fim, sem cena nenhuma no ar."""
    insert, remove = insertion(scene, "GC", studio=studio, in_window=in_window)
    engine.airing.sleep.release()
    if moment == "volta":
        sim.once("SceneTransitionStarted", lambda: sim.once("SceneTransitionStarted", remove))
    else:
        sim.once("SceneTransitionStarted", remove)
    insert()
    await finished(engine)
    assert_all_given_back(sim)
    assert not studio or monitors(sim)[1] in ("CAM FRENTE", "CAM LADO")
    assert last_display().result == ("exibido" if moment == "volta" else "interrompido")


async def test_vizinha_da_cena_apagada_nao_fica_no_preview(engine, sim, insertion, monkeypatch):
    """A lista do OBS leva um tempo para se acertar, e até lá o GC no preview parece escolha do operador."""
    monkeypatch.setattr("app.obs.simulator.LIST_DELAY_S", 0.8)
    insert, remove = insertion("NOTICIA AUTO", "GC", studio=True, in_window=True)
    engine.airing.sleep.release()
    sim.once("SceneTransitionStarted", lambda: sim.once("SceneTransitionStarted", remove))
    insert()
    await finished(engine)
    assert_all_given_back(sim)
    assert monitors(sim) == ("CAM FRENTE", "CAM LADO")


async def test_cena_apagada_no_fim_da_volta_nao_deixa_a_vizinha_no_preview(engine, sim, simulator, insertion, monkeypatch):
    insert, remove = insertion("NOTICIA AUTO", "GC", studio=True, in_window=True)
    clear, todo = engine.airing._clear_preview, [remove]

    async def then_removed(*args, **kwargs) -> bool:
        found = await clear(*args, **kwargs)
        if todo:
            simulator.run(todo.pop())
        return found

    monkeypatch.setattr(engine.airing, "_clear_preview", then_removed)
    engine.airing.sleep.release()
    insert()
    await finished(engine)
    assert_all_given_back(sim)
    assert monitors(sim) == ("CAM FRENTE", "CAM LADO")


async def test_cena_do_sistema_que_ja_estava_no_preview_volta_sem_espera(engine, sim, simulator, monkeypatch):
    """Quem deixou o GC no preview (para mexer nele, por exemplo) o encontra lá, e a volta não espera por nada."""
    monkeypatch.setattr("app.automation.airing.LIST_CHECK_S", 60)
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": True}))
    sim.preview = sim.scene("GC").uuid
    add_news()
    engine.airing.sleep.release()
    engine.insert_news_now()
    await finished(engine)
    assert_all_given_back(sim)
    assert monitors(sim) == ("CAM FRENTE", "GC")


async def test_insercao_que_percebe_o_corte_sozinha_desfaz_tudo_na_hora(engine, sim, simulator, monkeypatch):
    """A leitura que mostra o corte é da própria inserção: quando chega a ordem de parar, ela já está desfazendo."""
    check = engine.airing._check_picture

    async def after_a_cut(*scenes) -> None:
        simulator.run(lambda: sim.cut(sim.scene("CAM LADO").uuid))
        await check(*scenes)

    monkeypatch.setattr(engine.airing, "_check_picture", after_a_cut)
    add_news()
    engine.insert_news_now()
    await finished(engine)
    assert_all_given_back(sim, "CAM LADO")
    assert last_display().result == "interrompido"


async def test_cena_do_sistema_que_alguem_escolhe_no_meio_da_insercao_fica(engine, sim, simulator, monkeypatch):
    monkeypatch.setattr("app.automation.airing.LIST_CHECKS", 5)
    add_news()
    engine.insert_news_now()
    await on_air(engine)
    simulator.run(lambda: sim.cut(sim.scene("PATROCINIO AUTO").uuid))
    await finished(engine)
    assert_all_given_back(sim, "PATROCINIO AUTO")


async def test_cena_da_insercao_apagada_com_uma_do_operador_ao_lado(engine, sim, simulator, operator_scene):
    simulator.run(lambda: put_below(sim, "NOTICIA AUTO", "ANUNCIO DO OPERADOR"))
    add_news()
    engine.insert_news_now()
    await on_air(engine)
    simulator.run(lambda: sim.r_RemoveScene({"sceneName": "NOTICIA AUTO"}))
    await finished(engine)
    assert_all_given_back(sim, "ANUNCIO DO OPERADOR")


async def test_cena_apagada_no_instante_da_volta(engine, sim, simulator):
    add_news()
    simulator.run(lambda: put_below(sim, "NOTICIA AUTO", "GC"))
    engine.insert_news_now()
    await on_air(engine)
    original = sim.r_SetCurrentSceneTransitionDuration

    def remove_first(data):
        sim.r_SetCurrentSceneTransitionDuration = original
        sim.r_RemoveScene({"sceneName": "NOTICIA AUTO"})
        return original(data)

    sim.r_SetCurrentSceneTransitionDuration = remove_first
    engine.airing.sleep.release()
    await finished(engine)
    assert_all_given_back(sim)


# ------------------------------------------------------------------- horários
class Clock:
    """Relógio do motor, num bloco de 10 min que começa às 14h."""

    def __init__(self) -> None:
        self.block = datetime.combine(date.today(), datetime.min.time(), local_tz()) + timedelta(hours=14)
        self.value = self.block

    def __call__(self) -> datetime:
        return self.value

    def at(self, minutes: float) -> None:
        self.value = self.block + timedelta(minutes=minutes)


@pytest.fixture
def clock(engine):
    """Relógio parado e agendador na mão do teste."""
    engine._loop_task.cancel()
    engine.now, engine._last_tick = Clock(), None  # senão, depois das 14h, parece que o relógio do PC voltou
    engine.airing.sleep.release()
    configure(intervalo_minimo_entre_insercoes_s=0)
    return engine.now


@pytest.mark.parametrize("gone", ["cena do card", "fonte do vídeo"])
async def test_cena_do_sistema_incompleta_nao_segura_o_rodizio(engine, services, sim, simulator, clock, add_video, gone):
    """O primeiro da fila usa uma cena ou fonte do sistema que alguém apagou no OBS: o seguinte entra no mesmo horário, e
    ele volta na vez dele assim que 'Preparar cenas' conserta."""
    def add_card() -> Sponsor:
        return sponsors.create_sponsor({"name": "Padaria Exemplo", "material_type": "card", "phrase": "Pão quente"})

    configure(patrocinador_ativo=True)
    if gone == "cena do card":
        first, second = add_card(), add_video("Mercado Exemplo", 0.8)
        simulator.run(lambda: sim.r_RemoveScene({"sceneName": "PATROCINIO CARD"}))
    else:
        first, second = add_video("Mercado Exemplo", 0.8), add_card()
        scene = sim.scene("PATROCINIO AUTO")
        item = next(i for i in scene.items if i.source == sim.input("PATROCINIO AUTO (vídeo)").uuid)
        simulator.run(lambda: sim.r_RemoveSceneItem({"sceneUuid": scene.uuid, "sceneItemId": item.id}))
    await services.obs.refresh()
    engine.turn_on(SYSTEM_PRINCIPAL)
    clock.at(7)
    await engine.tick()
    await finished(engine)
    assert displays() == [("patrocinador", first.name, "pulado"), ("patrocinador", second.name, "exibido")]
    assert "use 'Preparar cenas'" in engine.status()["eventos_recentes"][1]["texto"]
    assert engine.status()["patrocinadores_com_defeito"] == {}  # o material dele está bom
    await control.prepare_scenes(services)
    clock.at(17)
    await engine.tick()
    await finished(engine)
    assert displays()[-1] == ("patrocinador", first.name, "exibido")


async def test_rodizio_todo_sem_a_cena_diz_o_que_fazer(engine, services, sim, simulator, clock):
    configure(patrocinador_ativo=True)
    for name in ("Padaria Exemplo", "Ótica Exemplo"):
        sponsors.create_sponsor({"name": name, "material_type": "card"})
    simulator.run(lambda: sim.r_RemoveScene({"sceneName": "PATROCINIO CARD"}))
    await services.obs.refresh()
    engine.turn_on(SYSTEM_PRINCIPAL)
    for minutes in (7, 7.5, 8, 9):
        clock.at(minutes)
        await engine.tick()
        await finished(engine)
    assert displays() == [("patrocinador", "", "pulado")]
    assert "use 'Preparar cenas'" in last_display().reason


async def test_noticia_e_patrocinador_no_horario(engine, sim, clock, add_video):
    configure(noticia_ativa=True, patrocinador_ativo=True)
    add_news("Automática das duas")
    add_video("Mercado Exemplo", 0.8)
    engine.turn_on(SYSTEM_PRINCIPAL)
    assert engine.next_events(2) == ["notícia às 14:02", "patrocinador às 14:07"]
    clock.at(1.4)
    await engine.tick()
    assert not any(slot.preparing for slot in engine.slots.values())
    clock.at(1.6)  # 24 s antes: escolhe e baixa a foto
    await engine.tick()
    await eventually(lambda: any(slot.prepared for slot in engine.slots.values()))
    assert engine.current is None
    clock.at(2)
    await engine.tick()
    assert engine.status()["estado"] == "EXECUTANDO_INSERCAO"
    await finished(engine)
    clock.at(7)
    await engine.tick()
    await finished(engine)
    clock.at(8)
    await engine.tick()  # cada horário vale uma vez só
    assert not engine.busy
    assert displays() == [("noticia", "AUTOMÁTICA DAS DUAS", "exibido"), ("patrocinador", "Mercado Exemplo", "exibido")]
    assert last_display().trigger == "automatico" and last_display().block_start is not None


async def test_sem_noticia_tenta_ate_o_limite_e_anota(engine, clock):
    configure(noticia_ativa=True)
    engine.turn_on(SYSTEM_PRINCIPAL)
    for minutes in (2, 2.1, 5):
        clock.at(minutes)
        await engine.tick()
        await eventually(lambda: not any(slot.preparing for slot in engine.slots.values()))
    assert displays() == []
    clock.at(9)
    await engine.tick()
    assert (last_display().result, last_display().kind) == ("pulado", "noticia")
    assert "nenhuma notícia publicada" in last_display().reason


async def test_noticia_que_aparece_dentro_do_prazo_ainda_entra(engine, clock):
    configure(noticia_ativa=True)
    engine.turn_on(SYSTEM_PRINCIPAL)
    clock.at(2)
    await engine.tick()
    await eventually(lambda: any(slot.reason for slot in engine.slots.values()))
    add_news("Chegou agora")
    clock.at(4)
    await engine.tick()
    await eventually(lambda: any(slot.prepared for slot in engine.slots.values()))
    await engine.tick()
    await finished(engine)
    assert displays() == [("noticia", "CHEGOU AGORA", "exibido")]


@pytest.mark.parametrize("reason", ["bloqueada", "exibida à mão", "apagada"])
async def test_noticia_preparada_que_deixou_de_valer_da_lugar_a_outra(engine, clock, reason):
    configure(noticia_ativa=True)
    add_news("Reserva", minutes_ago=30)
    chosen = add_news("Escolhida", minutes_ago=1)
    engine.turn_on(SYSTEM_PRINCIPAL)
    clock.at(1.6)
    await engine.tick()
    await eventually(lambda: any(slot.prepared for slot in engine.slots.values()))
    if reason == "exibida à mão":
        engine.insert_news_now(chosen)
        await finished(engine)
    with db_session() as session:
        if reason == "bloqueada":
            session.get(NewsItem, chosen).blocked = True
        elif reason == "apagada":
            session.delete(session.get(NewsItem, chosen))
    clock.at(2)
    await engine.tick()
    await eventually(lambda: not any(slot.preparing for slot in engine.slots.values()))
    await engine.tick()
    await finished(engine)
    assert displays()[-1] == ("noticia", "RESERVA", "exibido")


async def test_site_lento_segura_a_vez_da_noticia_e_e_explicado(engine, clock, monkeypatch):
    configure(noticia_ativa=True)
    answer, calls = asyncio.Event(), []

    async def slow(*_args):
        calls.append(1)
        await answer.wait()
        return None, "o site não respondeu"

    monkeypatch.setattr("app.news.collector.prepare_news", slow)
    engine.turn_on(SYSTEM_PRINCIPAL)
    for minutes in (1.6, 2, 3, 5):
        clock.at(minutes)
        await engine.tick()
        await asyncio.sleep(0)
    assert len(calls) == 1 and not engine.busy  # uma preparação de cada vez
    clock.at(9)
    await engine.tick()
    assert last_display().reason == "a preparação da notícia demorou demais"
    answer.set()


async def test_relogio_do_pc_acertado_para_tras_nao_para_a_automacao(engine, clock, add_video):
    """PC 3 h adiantado e depois acertado: os horários dessas 3 h já constavam como feitos."""
    configure(patrocinador_ativo=True, intervalo_minimo_entre_insercoes_s=60)
    for name in ("Mercado Exemplo", "Padaria Exemplo"):
        add_video(name)
    engine.turn_on(SYSTEM_PRINCIPAL)
    clock.at(7)
    await engine.tick()
    await finished(engine)
    engine.last_insertion_end += timedelta(hours=3)  # a hora em que terminou, pelo relógio errado
    with db_session() as session:
        session.query(Sponsor).filter(Sponsor.show_count == 1).one().last_shown_at += timedelta(hours=3)
    clock.at(-180)
    await engine.tick()
    assert "relógio" in engine.events[-1].text
    clock.at(-173)
    await engine.tick()
    await finished(engine)
    assert [result for *_, result in displays()] == ["exibido", "exibido"]
    assert sponsors.next_in_rotation().name == "Padaria Exemplo"  # a exibição "no futuro" não prende o rodízio


async def test_o_ultimo_erro_diz_quando_foi(engine, clock, add_video):
    add_video("Vídeo quebrado", None)
    clock.at(3)
    engine.insert_sponsor_now(1)
    await finished(engine)
    assert engine.status()["ultimo_erro"].startswith(f"{clock():%d/%m} 14:03, Patrocinador 'Vídeo quebrado': ")


async def test_fora_da_camera_espera_e_entra_quando_volta(engine, services, sim, simulator, clock):
    configure(noticia_ativa=True, retomar_pausa_manual_min=0)
    add_news()
    simulator.run(lambda: sim.cut(sim.add_scene("VINHETA").uuid))
    await eventually(lambda: services.obs.state.program.name == "VINHETA")
    engine.turn_on(SYSTEM_PRINCIPAL)
    clock.at(1.6)
    await engine.tick()
    await eventually(lambda: any(slot.prepared for slot in engine.slots.values()))
    clock.at(2)
    await engine.tick()
    assert not engine.busy
    await services.switcher.cut(services.obs.state.scene_by_name("CAM FRENTE"), TransitionConfig(tipo="cut"))
    clock.at(3)
    await engine.tick()
    await finished(engine)
    assert displays()[-1][2] == "exibido"


async def test_horario_que_passou_antes_de_ligar_nao_dispara(engine, clock):
    configure(noticia_ativa=True)
    add_news()
    clock.at(2.5)
    engine.turn_on(SYSTEM_PRINCIPAL)
    await engine.tick()
    clock.at(9.5)
    await engine.tick()
    assert displays() == [] and not engine.slots


async def test_defeito_no_ar_deixa_o_proximo_tentar_no_mesmo_bloco(engine, sim, clock, monkeypatch, add_video):
    configure(patrocinador_ativo=True)
    add_video("Trava No Ar", 0.8)
    add_video("Bom", 0.8)
    load, seen = content.media.load, []

    async def first_breaks(obs, source, path):
        seconds = await load(obs, source, path)
        if not seen:
            sim.videos[str(path)] = None
        seen.append(path)
        return seconds

    monkeypatch.setattr(content.media, "load", first_breaks)
    monkeypatch.setattr("app.automation.airing.VIDEO_START_S", 0.3)
    engine.turn_on(SYSTEM_PRINCIPAL)
    for minutes in (7, 8):
        clock.at(minutes)
        await engine.tick()
        await finished(engine)
    assert displays() == [("patrocinador", "Trava No Ar", "falhou"), ("patrocinador", "Bom", "exibido")]


async def test_pausa_volta_sozinha_depois_de_minutos_sem_mexida(engine, services, sim, simulator, clock):
    engine.turn_on(SYSTEM_PRINCIPAL)
    simulator.run(lambda: sim.cut(sim.scene("CAM LADO").uuid))
    await eventually(lambda: engine.mode == Mode.PAUSADO_MANUAL)
    assert engine.status()["retomada_automatica"] == "14:05"
    clock.at(4)
    simulator.run(lambda: sim.cut(sim.scene("CAM FRENTE").uuid))  # cada mexida recomeça a contagem
    await eventually(lambda: engine.status()["retomada_automatica"] == "14:09")
    clock.at(8.9)
    await engine.tick()
    assert engine.mode == Mode.PAUSADO_MANUAL
    clock.at(9)
    await engine.tick()
    assert engine.mode == Mode.LIGADO
    assert "retomada_automatica" in actions()


async def test_o_que_venceu_durante_a_pausa(engine, services, sim, simulator, clock):
    """Se ainda está no prazo, entra na volta; se perdeu o prazo, fica anotado que foi por causa da pausa."""
    configure(noticia_ativa=True, retomar_pausa_manual_min=5)
    add_news()
    engine.turn_on(SYSTEM_PRINCIPAL)
    clock.at(1)
    simulator.run(lambda: sim.cut(sim.scene("CAM LADO").uuid))
    await eventually(lambda: engine.mode == Mode.PAUSADO_MANUAL)
    clock.at(6)
    await engine.tick()
    await eventually(lambda: any(slot.prepared for slot in engine.slots.values()))
    await engine.tick()
    await finished(engine)
    assert displays() == [("noticia", "NOVA PONTE É INAUGURADA", "exibido")]
    clock.at(11)
    simulator.run(lambda: sim.cut(sim.scene("CAM FRENTE").uuid))
    await eventually(lambda: engine.mode == Mode.PAUSADO_MANUAL)
    clock.at(19.5)
    await engine.tick()
    assert (last_display().result, last_display().reason) == ("pulado", "a automação estava pausada por mexida manual")


@pytest.fixture
async def restart(services, env, engine):
    """Reinicia o serviço, como o Windows faria, e devolve o motor novo no mesmo relógio."""
    again = Services(env, news_transport=httpx.MockTransport(lambda _r: httpx.Response(503)))

    async def run(**config):
        await services.stop()
        configure(**config)
        again.engine.now = engine.now
        await again.start()
        return again.engine

    yield run
    await again.stop()


def last_event(engine) -> str:
    return engine.status()["eventos_recentes"][0]["texto"]


@pytest.mark.parametrize(("resume", "mode", "text"), [
    (True, Mode.LIGADO, "religado"), (False, Mode.DESLIGADO, "ficou desligado")])
async def test_reinicio_com_o_modo_ligado(engine, restart, clock, resume, mode, text):
    engine.turn_on(SYSTEM_PRINCIPAL)
    again = await restart(retomar_apos_reinicio=resume)
    assert again.mode == mode
    assert text in last_event(again)
    assert "modo_apos_reinicio" in actions()


async def test_reinicio_com_o_modo_desligado_nao_tem_o_que_contar(engine, restart, clock):
    again = await restart(retomar_apos_reinicio=True)
    assert again.mode == Mode.DESLIGADO
    assert again.status()["eventos_recentes"] == []


async def test_reinicio_durante_a_pausa_volta_sozinho(engine, restart, sim, simulator, clock):
    configure(noticia_ativa=True, retomar_pausa_manual_min=5)
    add_news()
    engine.turn_on(SYSTEM_PRINCIPAL)
    simulator.run(lambda: sim.cut(sim.scene("CAM LADO").uuid))
    await eventually(lambda: engine.mode == Mode.PAUSADO_MANUAL)
    clock.at(4)  # faltava 1 minuto: a contagem recomeça com o serviço
    again = await restart(retomar_apos_reinicio=True)
    assert again.mode == Mode.PAUSADO_MANUAL
    assert again.status()["retomada_automatica"] == "14:09"
    assert "volta sozinha às 14:09" in last_event(again)
    clock.at(8.9)
    await again.tick()
    assert again.mode == Mode.PAUSADO_MANUAL
    clock.at(9)
    await again.tick()
    assert again.mode == Mode.LIGADO
    # a notícia das 14:02 venceu antes do reinício: pode já ter ido ao ar, então não entra de novo
    assert not again.busy
    assert displays() == []


async def test_reinicio_durante_a_pausa_sem_volta_automatica(engine, restart, sim, simulator, clock):
    configure(retomar_pausa_manual_min=0)
    engine.turn_on(SYSTEM_PRINCIPAL)
    simulator.run(lambda: sim.cut(sim.scene("CAM LADO").uuid))
    await eventually(lambda: engine.mode == Mode.PAUSADO_MANUAL)
    again = await restart(retomar_apos_reinicio=True)
    clock.at(59)
    await again.tick()
    assert again.mode == Mode.PAUSADO_MANUAL
    assert again.status()["retomada_automatica"] is None
    assert "quando alguém religar" in last_event(again)


async def test_reinicio_durante_a_pausa_sem_religar_depois_do_reinicio(engine, restart, sim, simulator, clock):
    engine.turn_on(SYSTEM_PRINCIPAL)
    simulator.run(lambda: sim.cut(sim.scene("CAM LADO").uuid))
    await eventually(lambda: engine.mode == Mode.PAUSADO_MANUAL)
    again = await restart(retomar_apos_reinicio=False)
    assert again.mode == Mode.DESLIGADO
    assert "ficou desligado" in last_event(again)


async def test_reinicio_com_erro_volta_ao_modo_de_antes(engine, restart, services, sim, simulator, clock):
    """O erro passa sozinho: o que fica guardado é o modo que valia antes dele."""
    add_news()
    engine.airing.sleep = Gate()
    engine.turn_on(SYSTEM_PRINCIPAL)
    engine.insert_news_now()
    await on_air(engine)
    await asyncio.to_thread(simulator.close)
    await eventually(lambda: not services.obs.state.connected)
    engine.airing.sleep.release()
    await finished(engine)
    assert engine.status()["estado"] == "ERRO"
    again = await restart(retomar_apos_reinicio=True)
    assert again.mode == Mode.LIGADO
    simulator.open()
    await eventually(nothing_to_undo)
    assert_all_given_back(sim)
    assert again.status()["estado"] == "LIGADO"
