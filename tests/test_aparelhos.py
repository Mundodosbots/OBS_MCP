"""Câmeras, microfones, NDI, telas e janelas: o que o PC do OBS enxerga e como entra numa cena."""

from __future__ import annotations

import asyncio
import io
import json

import pytest
from PIL import Image

from app import control
from app.db.models import AuditLog
from app.db.session import db_session
from app.mcp.registry import TOOLS
from app.mcp.server import INSTRUCTIONS
from app.obs import devices, photo, scenes
from app.obs.client import ObsError
from app.screens import studio
from app.screens.studio import Place
from tests.test_mcp import PENDING, agent, call, text_of  # noqa: F401 (agent é a fixture)

USB = [("Webcam C920", "Webcam C920:usb1"), ("Placa HDMI", "Placa HDMI:usb2")]
NDI = [("ESTUDIO (Câmera 1)", "ESTUDIO (Câmera 1)"), ("ESTUDIO (Câmera 2)", "ESTUDIO (Câmera 2)")]
TWINS = [("Padrão", "default"), ("Microfone (USB)", "{id-1}"), ("Microfone (USB)", "{id-2}")]
GATE = "rtsp://operador:s3nh4@192.0.2.9:554/stream1"


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(devices, "SEARCH_S", 0.02)
    monkeypatch.setattr(studio, "FIRST_IMAGE_S", 0.6)
    monkeypatch.setattr(studio, "CHANGED_S", 0.1)
    monkeypatch.setattr(photo, "WAKE_S", 0.5)
    monkeypatch.setattr(photo, "FRESH_S", 0.02)


@pytest.fixture
def sim(simulator):
    sim = simulator.sim
    sim.devices = {"dshow_input": list(USB), "ndi_source": list(NDI), "wasapi_input_capture": list(TWINS),
                   "wasapi_output_capture": [("Padrão", "default"), ("Alto-falantes", "{out-1}")],
                   "monitor_capture": [("Monitor: 1920x1080", "mon1")],
                   "window_capture": [("[player.exe]: Lista de hoje", "Lista:Janela:player.exe")],
                   "wasapi_process_output_capture": [("[player.exe]: Lista de hoje", "Lista:Janela:player.exe")]}
    sim.online = {GATE}
    # as webcams do OBS de mentira, com um aparelho de verdade: sem isto elas não teriam imagem
    for name, number in (("Webcam da frente", 8), ("Webcam do lado", 9)):
        sim.input(name).settings["video_device_id"] = f"{name}:usb{number}"
        sim.devices["dshow_input"].append((name, f"{name}:usb{number}"))
    return sim


def asked(sim, request: str) -> list[dict]:
    return [data for name, data in sim.requests if name == request]


def items(sim, scene: str) -> dict:
    return {(sim.inputs.get(i.source) or sim.scenes[i.source]).name: i for i in sim.scene(scene).items}


# ------------------------------------------------------------------------ ver
async def test_lista_pela_fonte_que_ja_existe(services, sim):
    created = len(asked(sim, "CreateInput"))
    found = await devices.listed(services, "camera")
    assert [device.name for device in found] == ["Webcam C920", "Placa HDMI", "Webcam da frente", "Webcam do lado"]
    assert [device.source for device in found] == ["", "", "Webcam da frente", "Webcam do lado"]
    assert len(asked(sim, "CreateInput")) == created  # não precisou de fonte provisória


async def test_lista_com_uma_fonte_provisoria_que_nao_deixa_rastro(services, sim):
    before = {scene.name: len(scene.items) for scene in sim.scenes.values()}
    sources = set(sim.inputs)
    assert [device.name for device in await devices.listed(services, "tela_do_pc")] == ["Monitor: 1920x1080"]  # sem o "[Selecione]"
    made = asked(sim, "CreateInput")[-1]
    assert made["sceneItemEnabled"] is False and made["sceneUuid"] != sim.program
    assert set(sim.inputs) == sources and before == {scene.name: len(scene.items) for scene in sim.scenes.values()}
    # se o OBS caiu no meio de uma procura, a próxima limpa o que ficou
    sim.add_input(f"{devices.PROBE} 1234", "monitor_capture", sim.scene("CAM LADO"), enabled=False)
    sim.devices["window_capture"] = []
    assert await devices.listed(services, "janela") == []
    assert not [source.name for source in sim.inputs.values() if source.name.startswith(devices.PROBE)]


async def test_a_provisoria_sai_mesmo_se_a_lista_falhar(services, sim):
    sim.fail["GetInputPropertiesListPropertyItems"] = 600
    with pytest.raises(ObsError):
        await devices.listed(services, "ndi")
    assert not [source.name for source in sim.inputs.values() if source.name.startswith(devices.PROBE)]


async def test_ndi_responde_na_segunda_consulta(services, sim):
    assert [device.name for device in await devices.listed(services, "ndi")] == [name for name, _value in NDI]
    sim.missing_kinds.add("ndi_source")
    with pytest.raises(devices.NoSuchKind, match="plugin NDI"):
        await devices.listed(services, "ndi")


async def test_escolher_pelo_nome_por_um_pedaco_ou_pelo_id(services, sim):
    assert (await devices.choose(services, "ndi", "câmera 2")).uuid == "ESTUDIO (Câmera 2)"
    assert (await devices.choose(services, "microfone", "{id-2}")).uuid == "{id-2}"
    with pytest.raises(ObsError, match="use o id"):
        await devices.choose(services, "microfone", "Microfone (USB)")
    with pytest.raises(ObsError, match="enxerga agora: 'ESTUDIO"):
        await devices.choose(services, "ndi", "Câmera 7")
    sim.devices["ndi_source"] = sim._ndi_found = []
    with pytest.raises(ObsError, match="não enxerga nenhuma fonte NDI"):
        await devices.choose(services, "ndi", "Câmera 1")


@pytest.mark.parametrize("text", ["", "192.0.2.9", "rtsp://", "C:/videos/x.mp4", "file:///c:/x.mp4", "rtsp://a b/c",
                                  "rtsp://192.0.2.9/(oculto)", "concat:a|b"])
def test_endereco_recusado(text):
    with pytest.raises(ObsError) as error:
        devices.address(text)
    assert "192.0.2.9" not in str(error.value)


# -------------------------------------------------------------------- na cena
async def test_camera_nova_entra_muda_e_ocupa_a_tela(services, sim):
    await studio.create_scene(services, "CAM TRÊS")
    made = await studio.add_device(services, "CAM TRÊS", "Câmera 3", "camera", USB[0][1], Place(),
                                   options={"res_type": 1, "resolution": "1920x1080"})
    source, item = sim.input("Câmera 3"), items(sim, "CAM TRÊS")["Câmera 3"]
    assert source.kind == "dshow_input" and source.muted and item.enabled
    assert source.settings == {"video_device_id": USB[0][1], "res_type": 1, "resolution": "1920x1080"}
    assert (item.transform["boundsWidth"], item.transform["boundsHeight"]) == (1920, 1080)
    assert "chega em 1920x1080" in made.text and "som dela está desligado" in made.text
    # o mesmo aparelho duas vezes daria uma imagem preta
    with pytest.raises(ObsError, match="já está no OBS: é a fonte 'Câmera 3'"):
        await studio.add_device(services, "CAM LADO", "Outra", "camera", USB[0][1], Place())
    with pytest.raises(ObsError, match="que não é câmera ou placa"):
        await studio.add_device(services, "CAM TRÊS", "CAM LADO", "camera", USB[1][1], Place())
    # repetir o mesmo pedido não duplica nem muda nada
    again = await studio.add_device(services, "CAM TRÊS", "câmera 3", "camera", USB[0][1], Place())
    assert again.data["situacao"] == "ja_existia" and source.settings["res_type"] == 1
    assert sum(i.source == source.uuid for i in sim.scene("CAM TRÊS").items) == 1


async def test_na_moldura_de_uma_tela(services, sim):
    await studio.create_scene(services, "Com moldura")
    sim.add_input("Tela", "browser_source", sim.scene("Com moldura"))
    await studio.add_device(services, "Com moldura", "NDI 1", "ndi", NDI[0][1], Place(30, 170, 1020, 476, "preencher", layer=0))
    box = items(sim, "Com moldura")["NDI 1"].transform
    assert [sim.inputs[i.source].name for i in sim.scene("Com moldura").items if i.transform["positionX"] > -10000] == ["NDI 1", "Tela"]
    assert (box["positionX"], box["boundsWidth"], box["boundsType"]) == (30, 1020, "OBS_BOUNDS_SCALE_OUTER")
    assert sim.input("NDI 1").settings == {"ndi_source_name": NDI[0][1], "ndi_behavior": 0}


async def test_camera_ip(services, sim):
    await studio.create_scene(services, "ENTRADA")
    made = await studio.add_device(services, "ENTRADA", "Câmera da entrada", "camera_ip", GATE, Place())
    settings = sim.input("Câmera da entrada").settings
    assert settings["input"] == GATE and settings["is_local_file"] is False and settings["log_changes"] is False
    assert settings["ffmpeg_options"] == "rtsp_flags=prefer_tcp" and "chega em" in made.text
    # trocar de endereço: a mesma fonte, com a posição que ela tinha
    await studio.adjust(services, "ENTRADA", "Câmera da entrada", Place(x=50, width=640))
    sim.online.add("http://192.0.2.10/video")
    changed = await studio.add_device(services, "ENTRADA", "Câmera da entrada", "camera_ip", "http://192.0.2.10/video", Place())
    assert changed.data["situacao"] == "trocada" and sim.input("Câmera da entrada").settings["input"] == "http://192.0.2.10/video"
    assert items(sim, "ENTRADA")["Câmera da entrada"].transform["positionX"] == 50
    for result in (made, changed):
        assert "192.0.2" not in result.text and "192.0.2" not in json.dumps(result.data)


async def test_sem_imagem_nada_fica(services, sim):
    """Com a senha errada, o OBS tentaria sem parar, e a câmera se bloquearia."""
    await studio.create_scene(services, "ENTRADA")
    sources, wrong = set(sim.inputs), GATE.replace("s3nh4", "0utr4")
    with pytest.raises(ObsError, match="nada foi mudado.*a senha") as error:
        await studio.add_device(services, "ENTRADA", "Câmera da entrada", "camera_ip", wrong, Place())
    assert set(sim.inputs) == sources and "192.0.2" not in str(error.value) and "0utr4" not in str(error.value)
    # na troca, a que funciona nem é tocada: o endereço novo é provado antes, escondido
    await studio.add_device(services, "ENTRADA", "Câmera da entrada", "camera_ip", GATE, Place())
    working, sources = sim.input("Câmera da entrada"), set(sim.inputs)
    since = working.since
    with pytest.raises(ObsError, match="nada foi mudado"):
        await studio.add_device(services, "ENTRADA", "Câmera da entrada", "camera_ip", wrong, Place())
    assert (working.settings["input"], working.since) == (GATE, since) and set(sim.inputs) == sources
    # a câmera está desligada, e a pessoa quer deixar pronto
    ready = await studio.add_device(services, "ENTRADA", "Câmera do portão", "camera_ip", wrong, Place(), even_dark=True)
    assert ready.data["situacao"] == "criada" and sim.input("Câmera do portão").settings["input"] == wrong


async def test_um_video_do_pc_nao_vira_camera(services, sim):
    sim.add_input("Abertura", "ffmpeg_source", sim.scene("CAM LADO"), local_file="C:/abertura.mp4")
    with pytest.raises(ObsError, match="'Abertura', que não é câmera IP"):
        await studio.add_device(services, "CAM LADO", "Abertura", "camera_ip", GATE, Place())
    assert sim.input("Abertura").settings == {"local_file": "C:/abertura.mp4"}


async def test_se_falhar_no_meio_nada_fica(services, sim):
    sources = set(sim.inputs)
    sim.fail["SetSceneItemTransform"] = 702
    with pytest.raises(ObsError):
        await studio.add_device(services, "CAM LADO", "Câmera 3", "camera", USB[0][1], Place())
    assert set(sim.inputs) == sources and "Câmera 3" not in items(sim, "CAM LADO")
    # e a que já existia volta ao aparelho de antes
    before = dict(sim.input("Webcam do lado").settings)
    with pytest.raises(ObsError):
        await studio.add_device(services, "CAM LADO", "Webcam do lado", "camera", USB[0][1], Place(x=10))
    assert sim.input("Webcam do lado").settings == before


async def test_microfone_novo_toca_e_acompanha_a_noticia(services, sim):
    await studio.add_device(services, "CAM FRENTE", "Convidado", "microfone", "{id-1}", Place(), with_sound=True)
    assert not sim.input("Convidado").muted and "Convidado" in sim.sounding(sim.frame)
    sim.global_audio["desktop1"] = "Som do PC"
    sim.add_input("Som do PC", "wasapi_output_capture")
    sim.add_item(sim.scene("CAM LADO"), sim.input("Som do PC").uuid)
    with pytest.raises(ObsError, match="toca em todas as cenas"):  # está em Configurações > Áudio, no aparelho padrão
        await studio.add_device(services, "CAM LADO", "Som", "som_do_pc", "default", Place(), with_sound=True)
    with pytest.raises(ObsError, match="já toca em todas as cenas"):
        await studio.add_existing(services, "CAM FRENTE", "Som do PC", Place())
    named = await studio.add_device(services, "CAM LADO", "Som", "som_do_pc", "{out-1}", Place(), with_sound=True)
    assert "'Som do PC' talvez já capte este mesmo som" in named.text


# ----------------------------------------------------------------------- foto
async def test_foto_espera_o_ndi_e_diz_qual_camera_esta_sem_imagem(services, sim):
    await studio.create_scene(services, "CAM NDI")
    made = await studio.add_device(services, "CAM NDI", "NDI 1", "ndi", NDI[0][1], Place())
    assert "chega em" not in made.text and not sim.input("NDI 1").seen
    sim.studio, sim.preview = True, sim.scene("CAM LADO").uuid
    taken, notice = await studio.picture(services, made.scene)
    assert taken and not notice and sim.input("NDI 1").seen  # passou pelo preview, só enquanto a foto era tirada
    assert sim.preview == sim.scene("CAM LADO").uuid
    sim.studio, sim.preview = False, ""
    away = await studio.add_device(services, "CAM NDI", "Câmera do portão", "camera_ip", "rtsp://192.0.2.77/x", Place(),
                                   even_dark=True)
    sim.add_input("Convidado", "wasapi_input_capture", sim.scene("CAM NDI"))  # um microfone não tem imagem mesmo
    assert "chega em" not in away.text
    sim.studio, sim.preview = True, sim.scene("CAM LADO").uuid
    _taken, notice = await studio.picture(services, away.scene)
    assert "não está chegando imagem de 'Câmera do portão'." in notice and "192.0.2" not in notice


async def test_tela_e_janela_so_acordam_quando_aparecem(services, sim):
    """Escondidas, elas não têm tamanho: esperar por ele recusaria as duas sempre."""
    await studio.create_scene(services, "TELA DO PC")
    for name, kind, value in (("Monitor", "tela_do_pc", "mon1"), ("Player", "janela", "Lista:Janela:player.exe")):
        made = await studio.add_device(services, "TELA DO PC", name, kind, value, Place())
        assert made.data["situacao"] == "criada" and "chega em" not in made.text
    _taken, notice = await studio.picture(services, made.scene)
    assert "modo estúdio do OBS está desligado" in notice and "SetStudioModeEnabled" in notice and "não está chegando" not in notice
    sim.studio, sim.preview = True, sim.scene("CAM LADO").uuid
    _taken, notice = await studio.picture(services, made.scene)
    assert not notice and sim.input("Player").seen and sim.preview == sim.scene("CAM LADO").uuid


def black(jpeg: bytes) -> bool:
    return sum(Image.open(io.BytesIO(jpeg)).convert("RGB").getpixel((40, 40))) < 40


async def test_foto_de_camera_escondida_nao_sai_preta(services, sim, monkeypatch):
    """Fora do ar, o OBS só guarda o quadro que chega no instante da foto: uma foto só daria preto quase sempre."""
    monkeypatch.setattr(photo, "NEWEST_S", 0.15)
    for number in range(4):
        scene = sim.add_scene(f"CAM {number}")
        sim.devices["dshow_input"].append((f"Webcam {number}", f"usb1{number}"))
        sim.add_input(f"Webcam {number}", "dshow_input", scene, video_device_id=f"usb1{number}")
        await asyncio.sleep(0.03)
        taken, _legend = await control.capture_image(services, f"CAM {number}" if number % 2 else f"Webcam {number}")
        assert not black(taken), number
    # cena no ar, ou sem câmera: uma foto só basta
    taken = len(asked(sim, "GetSourceScreenshot"))
    await control.capture_image(services)
    assert len(asked(sim, "GetSourceScreenshot")) == taken + 1


async def test_camera_que_ainda_nao_apareceu_vai_para_a_moldura(services, sim, pages):
    """O NDI só tem tamanho depois de aparecer: a tela montada antes disso levaria a cena inteira no lugar da câmera."""
    scene = sim.add_scene("CAM NDI")
    sim.add_input("NDI 1", "ndi_source", scene, ndi_source_name=NDI[0][1])
    sim.add_item(scene, sim.input("Áudio da mesa").uuid)
    state = await services.obs.fresh()
    camera = state.scene_by_name("CAM NDI")
    assert (await scenes.camera_source(services.obs, camera))[1] == "CAM NDI"
    assert (await scenes.camera_source(services.obs, camera, dark=True))[1] == "NDI 1"
    html = '<html><head><meta name="janela" content="30,170,1020,476"></head><body></body></html>'
    made = await studio.from_model(services, "TELA", "Tela", html, camera="CAM NDI")
    assert made.data["camera"] == "NDI 1"


# ------------------------------------------------------------------- pelo chat
def test_pelo_chat(agent, sim, pages):  # noqa: F811
    listed = json.loads(agent.use("listar_aparelhos"))["aparelhos"]
    assert list(listed) == ["camera", "ndi", "microfone", "som_do_pc", "tela_do_pc"]  # janelas, só a pedido
    assert listed["camera"][2] == {"nome": "Webcam da frente", "ja_e_a_fonte": "Webcam da frente"}
    assert [entry.get("id") for entry in listed["microfone"]] == [None, "{id-1}", "{id-2}"]  # o id, só com nomes iguais
    assert json.loads(agent.use("listar_aparelhos", tipo="janela"))["aparelhos"]["janela"][0]["nome"].endswith("Lista de hoje")

    agent.use("obs_live_criar_cena", nome="CAM ENTRADA")
    request = {"cena": "CAM ENTRADA", "nome": "Câmera da entrada", "tipo": "camera_ip", "endereco_da_camera": GATE}
    first = call(agent, agent.token, "por_aparelho_na_cena", request)  # rascunho fora do ar: não pergunta
    assert PENDING not in text_of(first) and not first.get("isError")
    added = agent.use("por_aparelho_na_cena", cena="CAM ENTRADA", nome="Webcam nova", tipo="camera", aparelho="c920", largura=400)
    assert "Fonte 'Webcam nova' (câmera ou placa de captura) criada na cena 'CAM ENTRADA'" in added
    assert items(sim, "CAM ENTRADA")["Webcam nova"].transform["boundsHeight"] == 225  # proporcional à imagem que chegou
    assert not agent.sim.input("Webcam nova").settings.get("resolution")

    # numa cena que já existia, e na troca de aparelho, pergunta antes. O endereço não aparece em lugar nenhum
    asked_first = text_of(call(agent, agent.token, "por_aparelho_na_cena", request | {
        "endereco_da_camera": "rtsp://operador:0utr4@192.0.2.10/x"}))
    assert PENDING in asked_first and "trocar o aparelho da fonte 'Câmera da entrada'" in asked_first
    on_air = text_of(call(agent, agent.token, "por_aparelho_na_cena", {
        "cena": "CAM FRENTE", "nome": "Convidado", "tipo": "microfone", "aparelho": "{id-1}"}))
    assert PENDING in on_air and "NO AR" in on_air and "com som" in on_air and "Convidado" not in [i.name for i in sim.inputs.values()]
    with db_session() as session:
        audited = json.dumps([[row.args, row.detail] for row in session.query(AuditLog)], ensure_ascii=False)
    for secret in ("s3nh4", "0utr4", "192.0.2"):
        assert secret not in audited and secret not in asked_first and secret not in text_of(first)
    assert "(oculto)" in audited

    # o que está errado aparece antes da pergunta
    assert "O PC do OBS enxerga agora" in agent.fails("por_aparelho_na_cena", cena="CAM FRENTE", nome="X", tipo="ndi", aparelho="z")
    assert "rtsp://" in agent.fails("por_aparelho_na_cena", cena="CAM FRENTE", nome="X", tipo="camera_ip")
    assert "Diga qual" in agent.fails("por_aparelho_na_cena", cena="CAM FRENTE", nome="X", tipo="camera")

    sim.missing_kinds.add("ndi_source")
    without = json.loads(agent.use("listar_aparelhos"))
    assert "ndi" not in without["aparelhos"] and "plugin NDI" in without["avisos"][0]


def test_os_tipos_do_chat_sao_os_do_sistema():
    schema = TOOLS["por_aparelho_na_cena"].input_schema()["properties"]
    assert schema["tipo"]["enum"] == list(devices.KINDS)
    listing = TOOLS["listar_aparelhos"].input_schema()["properties"]["tipo"]["enum"]
    assert set(listing) - {""} == set(devices.KINDS) - {devices.ADDRESS}
    assert "listar_aparelhos" in INSTRUCTIONS and "por_aparelho_na_cena" in INSTRUCTIONS
