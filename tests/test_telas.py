"""Telas em HTML: o que pode entrar numa página, as versões, quem a entrega ao OBS e a montagem nas cenas."""

from __future__ import annotations

import asyncio
import io
import json
import re

import pytest
from PIL import Image
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import control, settings_store
from app.arts import service as arts
from app.auth.permissions import SYSTEM_PRINCIPAL
from app.obs.client import ObsError
from app.programs import items
from app.programs import service as programs
from app.screens import live, service, studio, watch
from app.screens.service import Change, ScreenError
from app.screens.studio import Place
from app.settings_store import KEY_SCREENS, RadioConfig, ScreensConfig
from tests.conftest import eventually

HTML = "<!DOCTYPE html><html><head><title>x</title></head><body><h1 data-vivo='radio.nome'></h1></body></html>"
FRAMED = '<html><head><meta name="janela" content="30,170,1020,476"></head><body></body></html>'


def picture_art(name: str = "Logo") -> int:
    file = io.BytesIO()
    Image.new("RGB", (40, 30), "white").save(file, "PNG")
    return arts._store(file.getvalue(), name, origin="enviada", principal=SYSTEM_PRINCIPAL).id


# ------------------------------------------------------------- conferência do HTML
@pytest.mark.parametrize(("html", "problem"), [
    ("só texto", "HTML completo"),
    ("<p>" + "a" * service.MAX_HTML, "grande demais"),
    ("<p>senha=(oculto)</p>", "oculto"),
    ('<img src="arte:77">', "arte:77"),
    ('<meta name="janela" content="10,20,abc,40">', "moldura"),
    ('<meta name="janela" content="10,20,0,40">', "moldura"),
])
def test_html_recusado(env, html, problem):
    with pytest.raises(ScreenError, match=problem):
        service.check(html)


def test_avisa_do_que_nao_vai_carregar(env):
    html = ('<img src="https://example.com/a.png"><script src="//cdn.example.com/x.js"></script><style>@import '
            '"https://fonts.googleapis.com/css2?family=Oswald"; .a{background:url(https://example.com/b.png)}</style>'
            '<script>fetch("https://api.example.com/x")</script><a href="https://example.org">link comum não carrega nada</a>')
    checked = service.check(html)
    assert len(checked.warnings) == 1
    for blocked in ("https://example.com/a.png", "//cdn.example.com/x.js", "https://example.com/b.png",
                    "https://api.example.com/x"):
        assert blocked in checked.warnings[0]
    assert "googleapis" not in checked.warnings[0] and "example.org" not in checked.warnings[0]
    settings_store.save(KEY_SCREENS, ScreensConfig(sites=[f"https://{part}example.com" for part in ("", "cdn.", "api.")]))
    assert service.check(html).warnings == []


def test_molduras_da_camera(env):
    assert service.check(FRAMED).windows == [(30, 170, 1020, 476)]
    assert service.check(HTML).windows == []


def test_troca_de_trechos():
    html = "<b>um</b><b>dois</b><i>um</i>"
    assert service.edited(html, [Change("<b>um</b>", "<b>1</b>"), Change("dois", "2")]) == "<b>1</b><b>2</b><i>um</i>"
    assert service.edited(html, [Change("um", "1", everywhere=True)]) == "<b>1</b><b>dois</b><i>1</i>"
    with pytest.raises(ScreenError, match="aparece 2 vezes"):
        service.edited(html, [Change("um", "1")])
    with pytest.raises(ScreenError, match="não achei"):
        service.edited(html, [Change("dois", "2"), Change("três", "3")])


def test_versoes(env, monkeypatch):
    monkeypatch.setattr(service, "KEEP_VERSIONS", 3)
    screen = service.create("Vitrine", html="<p>1</p>", by="ana", width=800)
    assert (screen.version, screen.width, service.html_of(screen)) == (1, 800, "<p>1</p>")
    for n in range(2, 6):
        screen = service.save_version(screen.id, f"<p>{n}</p>", note=f"mudança {n}")
    assert [v.number for v in service.versions(screen.id)] == [5, 4, 3]
    assert service.html_of(screen) == "<p>5</p>" and service.html_of(screen, 3) == "<p>3</p>"
    with pytest.raises(ScreenError, match="não está guardada"):
        service.html_of(screen, 1)
    service.drop_version(screen.id, 5, 4)
    assert service.html_of(service.get(screen.id)) == "<p>4</p>"
    with pytest.raises(ScreenError, match="Já existe"):
        service.create("VITRÍNE", html="<p>x</p>")
    service.remove(screen.id)
    assert service.list_screens() == [] and not (env.media_dir / "telas" / str(screen.id)).exists()


def test_achar_a_tela(env):
    one, two = service.create("Ao vivo", html="<p>"), service.create("Ao vivo 2", html="<p>")
    assert service.find("AO VIVO").id == one.id and service.find(str(two.id)).id == two.id and service.find("vivo 2").id == two.id
    with pytest.raises(ScreenError, match="mais de uma"):
        service.find("ao")
    with pytest.raises(ScreenError, match="'Ao vivo', 'Ao vivo 2'"):
        service.find("nada")


# ------------------------------------------------------------------ a página pronta
def test_a_pagina_leva_os_dados_e_o_script_na_frente(env):
    number = picture_art()
    screen = service.create("T", html=f"<!DOCTYPE html><html lang='pt'><head><title>x</title><script>usa()</script></head>"
                                      f"<body><img src='arte:{number}'></body></html>")
    page = service.page(screen, {"radio": {"nome": "</script><script>alert(1)</script>"}})
    assert page.startswith("<!DOCTYPE html>") and f"src='/midia/{number}'" in page and "arte:" not in page
    assert "</script><script>alert" not in page  # um texto cadastrado não vira código
    assert page.index('id="vivo-dados"') < page.index("/vivo.js") < page.index("usa()")
    data = json.loads(re.search(r'id="vivo-dados">(.*?)</script>', page)[1])
    assert data["radio"]["nome"].startswith("</script>")


@pytest.mark.parametrize("html", ["<p>solto</p>", "<body><p>a</p></body>", "<HTML><body>a</body></HTML>"])
def test_pagina_incompleta_tambem_funciona(env, html):
    page = service.page(service.create("T", html=html, transparent=False), {})
    assert page.startswith("<!DOCTYPE html>") and "/vivo.js" in page and "html{background:#000}" in page


# ---------------------------------------------------------------------- os modelos
@pytest.mark.parametrize("name", sorted(service.templates()))
async def test_modelo_pronto(services, name):
    """Serve para qualquer rádio: tudo o que ele mostra vem do cadastro, e nada vem de fora."""
    checked = service.check(service.template(name))
    assert checked.warnings == [] and len(checked.windows) == 1 and service.templates()[name]
    x, y, width, height = checked.windows[0]
    assert x + width <= 1920 and y + height <= 1080
    empty, wrong = live.gaps(checked.html, live.data(services, service.create(name, html=checked.html)))
    assert wrong == [] and "radio.nome" in empty
    written = re.sub(r"(?s)<style.*?</style>|<script.*?</script>|<svg.*?</svg>|<[^>]+>", " ", checked.html)
    assert not re.search(r"\d{4}[-.\s]?\d{4}|@\w|www\.|\.com", written), "dado de alguém escrito no modelo"


async def test_o_que_falta_e_o_que_nao_existe(services):
    screen = service.create("T", html="<p>")
    used = ('<h1 data-vivo="textos.titulo">x</h1><b data-vivo="radio.nome"></b><b data-vivo="radio.nomi"></b><b data-vivo='
            '"titulo | nome"></b><i data-se="musica"></i><ul data-lista="listas.produtos | noticias"></ul><img data-vivo-src="logo">')
    empty, wrong = live.gaps(used, live.data(services, screen))
    assert empty == ["listas.produtos", "musica", "noticias", "radio.nome"]
    assert wrong == ["logo", "nome", "radio.nomi", "titulo"]  # fora de uma lista, só com o caminho inteiro
    items.save([(None, {"list_name": "animais", "title": "Rex"})])
    programs.save(None, {"name": "Feira", "is_default": True})
    used = '<p data-vivo="programa.titulo"></p><p data-vivo="programa.nome"></p><ul data-lista="Animais"></ul><ul data-lista="listas.Animais">'
    assert live.gaps(used, live.data(services, screen)) == ([], ["Animais (use listas.animais)", "programa.titulo"])


@pytest.mark.parametrize(("mode", "background", "ink", "light"), [
    ("RGBA", (0, 0, 0, 0), (255, 255, 255, 255), True), ("RGBA", (0, 0, 0, 0), (20, 30, 90, 255), False),
    ("RGB", (10, 10, 60), (255, 255, 255), False), ("RGB", (255, 255, 255), (0, 0, 0), False)])
def test_logo_claro_sem_fundo_pede_cartao_escuro(env, mode, background, ink, light):
    path = env.media_dir / "logo.png"
    picture = Image.new(mode, (200, 100), background)
    picture.paste(ink, (40, 20, 160, 80))
    picture.save(path)
    live.is_light.cache_clear()
    assert live.is_light(str(path)) is light


def test_sem_logo_nao_e_claro(env):
    assert not live.is_light("") and not live.is_light(str(env.media_dir / "nao-existe.png"))


def test_icones(browser):
    for name in ("whatsapp", "instagram", "youtube", "facebook", "tiktok", "site", "microfone", "nota"):
        drawing = browser.get(f"/icone/{name}.svg")
        assert drawing.status_code == 200 and b"<svg" in drawing.content, name


# ------------------------------------------------------------------ quem entrega
@pytest.fixture
def browser(app_client):
    """O navegador do OBS: neste PC, no endereço das telas."""
    return TestClient(app_client.app, base_url="http://telas.localhost:8770", client=("127.0.0.1", 5000))


def test_so_este_pc_ve_as_telas(app_client, browser):
    screen = service.create("T", html=HTML)
    assert browser.get(f"/{screen.id}").status_code == 200
    outside = TestClient(app_client.app, base_url="http://telas.localhost:8770", client=("10.0.0.9", 5000))
    assert outside.get(f"/{screen.id}").status_code == 404
    for header in ("CF-Connecting-IP", "X-Forwarded-For"):  # pedido que entrou pelo túnel
        assert browser.get(f"/{screen.id}", headers={header: "200.1.1.1"}).status_code == 404
    for visitor in (browser, outside):  # não há conversa por websocket aqui: recusada, e sem erro no sistema
        with pytest.raises(WebSocketDisconnect), visitor.websocket_connect(f"/{screen.id}"):
            pass


def test_as_telas_nao_alcancam_o_painel(app_client, browser):
    """Endereços separados: uma página escrita por outra pessoa não chega ao painel nem ao MCP, e o painel não a mostra."""
    screen = service.create("T", html=HTML)
    for path in ("/login", "/mcp", "/oauth/token", "/saude", "/static/app.js", "/sistema"):
        assert browser.get(path).status_code == 404, path
    assert app_client.get(f"/{screen.id}").status_code == 404
    policy = browser.get(f"/{screen.id}").headers["content-security-policy"]
    assert "default-src 'none'" in policy and "connect-src 'self'" in policy and "form-action 'none'" in policy
    assert "https:" not in policy.replace("https://fonts.googleapis.com", "").replace("https://fonts.gstatic.com", "")


def test_site_liberado_entra_na_regra(browser):
    settings_store.save(KEY_SCREENS, ScreensConfig(sites=["Example.com/pagina?x=1"]))
    screen = service.create("T", html=HTML)
    assert "img-src 'self' data: blob: https://example.com;" in browser.get(f"/{screen.id}").headers["content-security-policy"]


@pytest.mark.parametrize("site", ["http://example.com", "https://127.0.0.1", "localhost", "https://example.com; script-src *",
                                  "'unsafe-eval'", "*", "https://painel.localhost", "https://nas.local", "https://example.com:81",
                                  "https://eu@example.com"])
def test_site_que_nao_serve(site):
    with pytest.raises(ValueError):
        ScreensConfig(sites=[site])


def test_o_que_a_tela_recebe(app_client, browser):
    settings_store.save(settings_store.KEY_RADIO, RadioConfig(nome="Rádio Exemplo", whatsapp="(66) 90000-0000", avisos=["Oi"]))
    screen = service.create("T", html=HTML, texts={"titulo": "Bom dia"})
    data = browser.get("/dados", params={"tela": screen.id, "v": "1", "visivel": "1"}).json()
    assert data["tela"] == {"id": screen.id, "nome": "T", "versao": 1} and data["textos"] == {"titulo": "Bom dia"}
    assert data["radio"]["nome"] == "Rádio Exemplo" and data["letreiro"] == ["Oi"]
    assert data["programa"] is None and data["musica"] is None and data["tempo"] is None and data["grade"] == []
    code = browser.get(data["radio"]["whatsapp_qr"])
    assert code.headers["content-type"] == "image/svg+xml" and b"<svg xmlns" in code.content
    assert app_client.services.screens.lives[screen.id].visible
    for wrong in ({}, {"tela": "x"}, {"tela": "99"}, {"tela": "9" * 30}):
        assert browser.get("/dados", params=wrong).status_code == 404


def test_defeito_avisado_pela_pagina(app_client, browser):
    screen, watcher = service.create("T", html=HTML), app_client.services.screens
    for text in ("a não existe (linha 3)", "a não existe (linha 3)", "outra coisa"):
        assert browser.post(f"/defeito?tela={screen.id}&v=1", content=text.encode()).status_code == 204
    assert watcher.problems(screen) == ["a não existe (linha 3)", "outra coisa"]
    assert watcher.problems(service.save_version(screen.id, "<p>")) == []  # os da versão antiga não contam


def test_imagens_da_biblioteca(browser):
    number = picture_art()
    whole = browser.get(f"/midia/{number}")
    assert whole.status_code == 200 and whole.headers["content-type"].startswith("image/")
    part = browser.get(f"/midia/{number}", headers={"Range": "bytes=0-9"})  # vídeo é lido aos pedaços
    assert part.status_code == 206 and len(part.content) == 10
    for path in ("/midia/99", "/patrocinador/9/logo", "/icone/nada.svg", "/qr", "/qr?d=" + "a" * 600, "/99"):
        assert browser.get(path).status_code == 404, path
    assert browser.get("/icone/sol.svg").headers["content-type"] == "image/svg+xml"


# --------------------------------------------------------------- montagem no OBS
async def test_criar_cena(services, simulator):
    sim, program = simulator.sim, services.obs.state.program
    made = await studio.create_scene(services, "  AO VIVO –  PRINCIPAL ")
    scene = sim.scene("AO VIVO – PRINCIPAL")
    # a câmera e o áudio da mesa vão fora da tela, só pelo som: quando a cena entrar no ar, nada para de tocar
    assert made.data["situacao"] == "criada" and set(made.data["som_da_radio"]) == {"Webcam da frente", "Áudio da mesa"}
    assert len(scene.items) == 2 and all(i.enabled and i.transform["positionX"] < -10000 for i in scene.items)
    again = await studio.create_scene(services, "ao vivo – principal")
    assert again.data["situacao"] == "ja_existia" and sum(s.name == "AO VIVO – PRINCIPAL" for s in sim.scenes.values()) == 1
    assert services.obs.state.program == program and not sim.streaming and not sim.recording
    with pytest.raises(ObsError, match="fonte chamada 'Webcam da frente'"):
        await studio.create_scene(services, "Webcam da frente")
    with pytest.raises(ObsError, match="nome da cena"):
        await studio.create_scene(services, "  ")


async def test_criar_tela(services, simulator):
    sim = simulator.sim
    await studio.create_scene(services, "Tela nova")
    made = await studio.create_screen(services, "tela nova", "Fundo azul", Place(), checked=service.check(FRAMED), by="ana", fps=30)
    source, screen = sim.input("Fundo azul"), service.by_name("Fundo azul")
    assert source.settings == {
        "is_local_file": False, "url": f"http://telas.localhost:8770/{screen.id}", "width": 1920, "height": 1080, "fps_custom": True,
        "fps": 30, "css": "", "shutdown": False, "restart_when_active": False, "reroute_audio": False, "webpage_control_level": 0}
    assert screen.source_uuid == source.uuid and made.data["tela"]["versao"] == 1
    item = next(i for i in sim.scene("Tela nova").items if i.source == source.uuid)
    assert item.enabled and item.transform["boundsWidth"] == 1920 and item.transform["boundsType"] == "OBS_BOUNDS_SCALE_INNER"
    assert "posicao_x=30, posicao_y=170, largura=1020, altura=476" in made.text
    with pytest.raises(ScreenError, match="Já existe uma tela"):
        await studio.create_screen(services, "tela nova", "fundo AZUL", Place(), checked=service.check(HTML))
    with pytest.raises(ObsError, match="Já existe no OBS uma cena"):
        await studio.create_screen(services, "tela nova", "CAM LADO", Place(), checked=service.check(HTML))


@pytest.mark.parametrize("step", ["CreateInput", "SetSceneItemTransform", "SetSceneItemEnabled", "GetSceneItemTransform"])
async def test_se_falhar_no_meio_nada_fica_para_tras(services, simulator, step):
    sim = simulator.sim
    before = ({s.name for s in sim.scenes.values()}, {i.name for i in sim.inputs.values()})
    sim.fail[step] = 703
    with pytest.raises(ObsError):
        await studio.from_model(services, "Cena nova", "Tela nova", FRAMED)
    sim.fail.clear()
    await services.obs.refresh()
    assert ({s.name for s in sim.scenes.values()}, {i.name for i in sim.inputs.values()}) == before
    assert service.list_screens() == [] and list((services.settings.media_dir / "telas").glob("*/*")) == []


async def test_modelo_monta_a_cena_inteira(services, simulator, pages):
    sim = simulator.sim
    made = await studio.from_model(services, "Visual Rádio", "Visual (tela)", FRAMED, by="ana")
    scene = sim.scene("Visual Rádio")
    names = [sim.inputs[i.source].name for i in scene.items if i.transform["positionX"] > -10000]
    assert names == ["Webcam da frente", "Visual (tela)"]  # a câmera fica embaixo, e a tela tem o buraco
    camera = next(i for i in scene.items if sim.inputs[i.source].name == "Webcam da frente").transform
    assert (camera["positionX"], camera["positionY"], camera["boundsWidth"], camera["boundsHeight"]) == (30, 170, 1020, 476)
    assert camera["boundsType"] == "OBS_BOUNDS_SCALE_OUTER" and camera["cropToBounds"]
    assert made.data["camera"] == "Webcam da frente" and services.obs.state.program.name == "CAM FRENTE"
    taken, notice = await studio.picture(services, made.scene)
    assert taken and "modo estúdio" in notice


async def test_adicionar_fonte_existente(services, simulator):
    sim = simulator.sim
    ndi = sim.add_input("NDI estúdio", "ndi_source", sim.scene("CAM LADO"), ndi_source_name="PC (SAIDA)")
    untouched = dict(next(i for i in sim.scene("CAM LADO").items if i.source == ndi.uuid).transform)
    await studio.create_scene(services, "Nova")
    made = await studio.add_existing(services, "Nova", "NDI estúdio", Place(100, 50, 640, 360, "preencher", (10, None, None, 20), layer=0))
    item = sim.scene("Nova").items[0]
    assert item.source == ndi.uuid and made.data["situacao"] == "adicionada"
    assert (item.transform["positionX"], item.transform["boundsWidth"], item.transform["cropLeft"], item.transform["cropBottom"],
            item.transform["cropTop"]) == (100, 640, 10, 20, 0)
    again = await studio.add_existing(services, "Nova", "ndi", Place(x=0))
    assert again.data["situacao"] == "ajustada" and sum(i.source == ndi.uuid for i in sim.scene("Nova").items) == 1
    assert ndi.settings == {"ndi_source_name": "PC (SAIDA)"}  # nada muda na própria fonte
    assert next(i for i in sim.scene("CAM LADO").items if i.source == ndi.uuid).transform == untouched
    # uma cena de câmera entra só com a imagem dela, sem o letreiro que vai por cima
    camera = await studio.add_existing(services, "Nova", "CAM FRENTE", Place(width=320))
    assert camera.data["fonte"]["nome"] == "Webcam da frente" and camera.data["fonte"]["altura"] == 180
    with pytest.raises(ObsError, match="dentro dela mesma"):
        await studio.add_existing(services, "Nova", "Nova", Place())
    with pytest.raises(ObsError, match="Não existe fonte ou cena"):
        await studio.add_existing(services, "Nova", "não tem", Place())


async def test_ajustar_so_muda_o_que_foi_pedido(services, simulator):
    sim = simulator.sim
    await studio.create_scene(services, "Nova")
    await studio.add_existing(services, "Nova", "Webcam da frente", Place(10, 20, 640, 360, "conter"))
    before = dict(sim.scene("Nova").items[-1].transform)
    await studio.adjust(services, "Nova", "webcam", Place(x=500))
    assert sim.scene("Nova").items[-1].transform == before | {"positionX": 500.0}
    await studio.adjust(services, "Nova", "webcam", Place(width=320))
    assert sim.scene("Nova").items[-1].transform["boundsHeight"] == 180
    await studio.adjust(services, "Nova", "webcam", Place(rotation=5, layer=0, visible=False, crop=(None, None, 7, None)))
    item = next(i for i in sim.scene("Nova").items if i.transform["positionX"] == 500)
    assert item.transform["rotation"] == 5 and item.transform["cropTop"] == 7 and not item.enabled


async def test_so_sugere_a_camera_enquanto_a_moldura_esta_vazia(services, simulator):
    await studio.create_scene(services, "Ao vivo")
    made = await studio.create_screen(services, "Ao vivo", "Tela", Place(), checked=service.check(FRAMED))
    assert "lugar para câmera em 30,170 (1020x476)" in made.text
    await studio.add_existing(services, "Ao vivo", "Webcam da frente", Place(x=30, y=170, width=1020, height=476, fit="preencher"))
    screen = service.by_name("Tela")
    assert "lugar para câmera" not in (await studio.edit(services, screen, html=FRAMED + " ")).text
    moved = FRAMED.replace("30,170", "60,200")
    assert "lugar para câmera em 60,200" in (await studio.edit(services, service.get(screen.id), html=moved)).text


async def test_duplicar_cena(services, simulator):
    sim = simulator.sim
    original = [(i.source, i.enabled, dict(i.transform)) for i in sim.scene("CAM FRENTE").items]
    await studio.duplicate_scene(services, "CAM FRENTE", "Ensaio")
    copy = [(i.source, i.enabled, dict(i.transform)) for i in sim.scene("Ensaio").items]
    assert copy == original == [(i.source, i.enabled, i.transform) for i in sim.scene("CAM FRENTE").items]
    with pytest.raises(ObsError, match="outro nome"):
        await studio.duplicate_scene(services, "CAM FRENTE", "ensaio")


async def test_renomear_acompanha_quem_usa(services, simulator):
    sim = simulator.sim
    await studio.from_model(services, "Vitrine", "Vitrine (tela)", HTML)
    program = programs.save(None, {"name": "Feira", "scene_name": "Vitrine", "scene_uuid": sim.scene("Vitrine").uuid})
    await studio.rename(services, "Vitrine (tela)", "Tela da feira")
    await studio.rename(services, "vitrine", "Feira no ar")
    assert service.by_name("Tela da feira") and sim.input("Tela da feira") and sim.scene("Feira no ar")
    assert programs.get(program.id).scene_name == "Feira no ar"
    with pytest.raises(ObsError, match="do sistema"):
        await studio.rename(services, "NOTICIA AUTO", "Outra")
    with pytest.raises(ObsError, match="Já existe"):
        await studio.rename(services, "Feira no ar", "cam lado")


async def test_mudar_e_voltar_versao(services, simulator):
    sim = simulator.sim
    await studio.from_model(services, "Vitrine", "Tela", "<p>azul</p>")
    screen = service.by_name("Tela")
    done = await studio.edit(services, screen, changes=[Change("azul", "verde")], note="cor", by="ana")
    assert "Versão 2 (a anterior, 1, volta com restaurar_tela)" in done.text
    assert sim.input("Tela").refreshed == 1  # fora do ar, a página é recarregada pelo OBS
    screen = service.get(screen.id)
    await studio.edit(services, screen, fps=60, sound=True)
    assert sim.input("Tela").settings["fps"] == 60 and sim.input("Tela").settings["reroute_audio"] and not sim.input("Tela").muted
    await studio.restore(services, service.get(screen.id), None, by="ana")
    screen = service.get(screen.id)
    assert (screen.version, service.html_of(screen)) == (3, "<p>azul</p>")
    with pytest.raises(ScreenError, match="não os dois"):
        await studio.edit(services, screen, html="<p>", changes=[Change("a", "b")])
    with pytest.raises(ScreenError, match="Diga o que mudar"):
        await studio.edit(services, screen)


async def test_mudanca_que_falha_volta_atras(services, simulator):
    await studio.from_model(services, "Vitrine", "Tela", "<p>azul</p>")
    screen = service.by_name("Tela")
    simulator.sim.fail["SetInputSettings"] = 703
    with pytest.raises(ObsError):
        await studio.edit(services, screen, html="<p>verde</p>", fps=60)
    screen = service.get(screen.id)
    assert (screen.version, screen.fps, service.html_of(screen)) == (1, 30, "<p>azul</p>")


async def test_pagina_de_fora(services, simulator, monkeypatch):
    async def resolve(host: str, _port: int) -> list[str]:
        return ["127.0.0.1"] if host == "interno.test" else ["93.184.216.34"]

    monkeypatch.setattr("app.net.resolve_host", resolve)
    await studio.create_scene(services, "Nova")
    for url in ("http://exemplo.test", "https://interno.test", "file:///C:/x.html", "https://a:b@exemplo.test"):
        with pytest.raises(ObsError):
            await studio.create_screen(services, "Nova", "Placar", Place(), url=url)
    await studio.create_screen(services, "Nova", "Placar", Place(), url="https://exemplo.test/placar", transparent=True)
    source = simulator.sim.input("Placar")
    assert source.settings["url"] == "https://exemplo.test/placar" and "background-color" in source.settings["css"]
    assert source.settings["reroute_audio"] and source.muted  # o som dela não escapa para o PC nem vai ao ar


async def test_tirar_e_por_de_volta(services, simulator):
    sim = simulator.sim
    await studio.from_model(services, "Vitrine", "Tela", HTML)
    await studio.take_out(services, "Vitrine", "Tela")
    assert "Tela" not in {i.name for i in sim.inputs.values()} and service.by_name("Tela")
    with pytest.raises(ScreenError, match="não está em nenhuma cena.*adicionar_fonte_existente"):
        await studio.from_model(services, "Outra", "Tela", HTML)
    back = await studio.add_existing(services, "Vitrine", "Tela", Place())
    assert "voltou" in back.text and service.by_name("Tela").source_uuid == sim.input("Tela").uuid
    sim.add_input("Só aqui", "image_source", sim.scene("Vitrine"))
    with pytest.raises(ObsError, match="o OBS a apagaria"):
        await studio.take_out(services, "Vitrine", "Só aqui")


async def test_quando_perguntar(services, simulator):
    sim = simulator.sim
    await studio.create_scene(services, "Rascunho")
    find = lambda name: services.obs.state.scene_by_name(name)  # noqa: E731
    await services.obs.refresh()
    assert await studio.why_ask(services, find("Rascunho")) == ""
    assert "NO AR" in await studio.why_ask(services, find("CAM FRENTE"))
    assert "já existia" in await studio.why_ask(services, find("CAM LADO"))
    programs.save(None, {"name": "Feira", "scene_name": "Rascunho", "scene_uuid": sim.scene("Rascunho").uuid})
    assert "tela do programa 'Feira'" in await studio.why_ask(services, find("Rascunho"))
    sim.add_item(sim.scene("CAM FRENTE"), sim.scene("Rascunho").uuid)  # dentro da que está no ar também conta
    assert "NO AR" in await studio.why_ask(services, find("Rascunho"))


async def test_tela_de_um_programa_so_mostra_os_dados_dele(services, simulator):
    await studio.from_model(services, "Vitrine", "Tela", HTML)
    scene = simulator.sim.scene("Vitrine").uuid
    fair = programs.save(None, {"name": "Feira", "scene_name": "Vitrine", "scene_uuid": scene})
    assert "de 'Feira'" in (await studio.follow_programs(services, {scene}))[0] and service.by_name("Tela").program_id == fair.id
    assert await studio.follow_programs(services, {scene}) == []
    programs.save(None, {"name": "Outra", "scene_name": "Vitrine", "scene_uuid": scene})  # de dois: vale quem estiver no ar
    await studio.follow_programs(services, {scene})
    assert service.by_name("Tela").program_id is None


# ------------------------------------------------------------- páginas que travam
async def test_tela_calada_e_recarregada(services, simulator, monkeypatch):
    sim, now = simulator.sim, [1000.0]
    monkeypatch.setattr(watch.Screens, "_clock", staticmethod(lambda: now[0]))
    await studio.from_model(services, "Vitrine", "Tela", HTML)
    services.screens.lives.clear()
    screen, watcher, source = service.by_name("Tela"), services.screens, sim.input("Tela")
    simulator.run(lambda: sim.cut(sim.scene("Vitrine").uuid))
    await eventually(lambda: services.obs.state.program.name == "Vitrine")
    await watcher.look()
    now[0] += 10
    watcher.heard(screen, version="1", visible=True)
    now[0] += 10
    await watcher.look()
    assert source.refreshed == 0
    now[0] += 10
    await watcher.look()
    await watcher.look()  # não insiste sem parar
    assert source.refreshed == 1
    simulator.run(lambda: sim.cut(sim.scene("CAM FRENTE").uuid))
    await eventually(lambda: "Tela" not in sim.shown_names() and sim.running is None)
    now[0] += 100  # escondida, a página acorda pouco: calada por mais tempo é normal
    watcher.heard(screen, version="1", visible=False)
    now[0] += 100
    await watcher.look()
    assert source.refreshed == 1


async def test_foto_espera_a_pagina_aparecer(services, monkeypatch):
    monkeypatch.setattr(watch, "PAINT_S", 0)
    screen, watcher = service.create("Tela", html=HTML), services.screens
    since = asyncio.get_running_loop().time()
    assert not await watcher.painted([screen], since=since, timeout_s=0.1)
    waiting = asyncio.create_task(watcher.painted([screen], since=since, timeout_s=5))
    for version, visible in (("1", False), ("0", True)):  # escondida, ou ainda com a versão antiga
        watcher.heard(screen, version=version, visible=visible)
        await asyncio.sleep(0.08)
        assert not waiting.done()
    watcher.heard(screen, version="1", visible=True)
    assert await waiting


async def test_foto_do_que_acabou_de_mudar_no_ar(services, simulator, monkeypatch):
    """No ar, a página busca os dados a cada 2 s: uma foto tirada antes disso mostraria a frase antiga."""
    monkeypatch.setattr(watch, "PAINT_S", 0)
    sim = simulator.sim
    await studio.from_model(services, "Vitrine", "Tela", HTML)
    screen, watcher = service.by_name("Tela"), services.screens
    simulator.run(lambda: sim.cut(sim.scene("Vitrine").uuid))
    await eventually(lambda: services.obs.state.program.name == "Vitrine" and sim.running is None)
    watcher.heard(screen, version="1", visible=True)  # agora há pouco, ainda com a frase antiga
    await asyncio.sleep(0.05)  # o relógio do Windows anda de 16 em 16 ms
    waiting = asyncio.create_task(control.capture_image(services, settled=True))
    await asyncio.sleep(0.3)
    assert not waiting.done()
    watcher.heard(screen, version="1", visible=True)
    assert (await waiting)[1].startswith("Cena no ar: Vitrine")
    assert (await control.capture_image(services))[0]  # a do painel, que se repete o dia todo, não espera


async def test_foto_de_cena_fora_do_ar_usa_o_preview_e_devolve(services, simulator, pages):
    sim = simulator.sim
    await studio.from_model(services, "Vitrine", "Tela", HTML)
    simulator.run(lambda: sim.r_SetStudioModeEnabled({"studioModeEnabled": True}))
    simulator.run(lambda: sim._set_preview(sim.scene("CAM LADO").uuid))
    await eventually(lambda: services.obs.state.preview and services.obs.state.preview.name == "CAM LADO")
    sim.requests.clear()
    taken, notice = await studio.picture(services, services.obs.state.scene_by_name("Vitrine"))
    shown = [d["sceneUuid"] for name, d in sim.requests if name == "SetCurrentPreviewScene"]
    assert taken and not notice and shown == [sim.scene("Vitrine").uuid, sim.scene("CAM LADO").uuid]
    assert sim.scenes[sim.preview].name == services.obs.state.preview.name == "CAM LADO"
    assert services.obs.state.program.name == "CAM FRENTE"


# ------------------------------------------------------------- animação por cima
async def test_animacao_entra_e_sai_sozinha(services, simulator):
    sim, overlay = simulator.sim, services.overlay
    before = [i.source for i in sim.scene("CAM FRENTE").items]
    text = await overlay.show(0.2, html="<p>Parabéns</p>", by="ana")
    assert "por cima de 'CAM FRENTE'" in text and "Animação por cima" in sim.shown_names()
    assert services.obs.state.program.name == "CAM FRENTE"
    await eventually(lambda: "Animação por cima" not in sim.shown_names())
    await eventually(lambda: [i.source for i in sim.scene("CAM FRENTE").items] == before)
    await overlay.show(30, html="<p>Outra</p>")
    assert service.by_name("Animação por cima").version == 2
    assert await overlay.stop() and [i.source for i in sim.scene("CAM FRENTE").items] == before
    assert not await overlay.stop()


async def test_tela_guardada_comeca_de_novo_quando_passa_por_cima(services, simulator):
    """A que foi criada antes, para conferir, já andou até o fim sozinha: sem recomeçar, nada apareceria."""
    await studio.create_scene(services, "Rascunho")
    await studio.create_screen(services, "Rascunho", "Parabéns", studio.Place(), checked=service.check("<p>Parabéns</p>"))
    source = simulator.sim.input("Parabéns")
    seen = source.refreshed
    await services.overlay.show(300, screen=service.by_name("Parabéns"))
    assert source.refreshed == seen + 1 and "Parabéns" in simulator.sim.shown_names()
    assert await services.overlay.stop() and "Parabéns" not in simulator.sim.shown_names()


async def test_animacao_esquecida_sai_quando_o_servico_volta(services, simulator):
    sim, overlay = simulator.sim, services.overlay
    await overlay.show(300, html="<p>Oi</p>")
    overlay._task.cancel()  # o serviço caiu com ela no ar
    await eventually(lambda: not overlay.showing)
    await overlay.clean_up()
    assert "Animação por cima" not in sim.shown_names()


async def test_animacao_que_ja_saiu_nao_volta_com_o_obs(services, simulator):
    """O OBS 32.2 nem sempre grava que a fonte saiu: derrubado logo depois, ele abre de novo com ela na cena."""
    sim, overlay, scene = simulator.sim, services.overlay, simulator.sim.scene("CAM FRENTE")
    await overlay.show(300, html="<p>Oi</p>")
    source, item = sim.input("Animação por cima"), scene.items[-1]
    assert await overlay.stop() and item not in scene.items and not await overlay.stop()

    def reopen() -> None:  # com o que estava no disco
        sim.inputs[source.uuid] = source
        scene.items.append(item)

    for _ in range(2):  # derrubado outra vez, volta outra vez
        simulator.run(reopen)
        await services.obs.refresh()
        await overlay.clean_up()
        assert item not in scene.items and "Animação por cima" not in sim.shown_names()

    await studio.create_scene(services, "Rascunho")
    await studio.create_screen(services, "Rascunho", "Parabéns", studio.Place(), checked=service.check("<p>Parabéns</p>"))
    await overlay.show(300, screen=service.by_name("Parabéns"))
    assert await overlay.stop()
    await studio.add_existing(services, "CAM FRENTE", "Parabéns", studio.Place())  # agora de propósito, para ficar
    await overlay.clean_up()
    assert "Parabéns" in sim.shown_names()


async def test_panico_tira_a_animacao(services, simulator):
    await services.overlay.show(300, html="<p>Oi</p>")
    await services.engine.panic(SYSTEM_PRINCIPAL)
    assert "Animação por cima" not in simulator.sim.shown_names()


async def test_panico_poe_a_camera_mesmo_que_a_animacao_nao_saia(services, simulator, monkeypatch):
    sim = simulator.sim
    simulator.run(lambda: sim.cut(sim.scene("CAM LADO").uuid))
    await eventually(lambda: services.obs.state.program.name == "CAM LADO" and sim.running is None)

    async def fails() -> None:
        raise ObsError("a cena sumiu")

    monkeypatch.setattr(services.engine, "on_panic", fails)
    text = await services.engine.panic(SYSTEM_PRINCIPAL)
    assert "no ar: CAM FRENTE; ERRO: a cena sumiu" in text and services.obs.state.program.name == "CAM FRENTE"
