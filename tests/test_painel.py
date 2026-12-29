"""Painel web: páginas, permissões, formulários e ações."""

from __future__ import annotations

import errno
import io
import json
import math
import re
from datetime import timedelta
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from PIL import Image

from app import backup, settings_store
from app.automation.engine import Mode
from app.db.models import AuditLog, DisplayLog, NewsItem, PersonalToken, User
from app.db.session import db_session
from app.main import MAX_BODY
from app.obs import scenes
from app.obs.state import ObsState
from app.programs import service as programs
from app.screens import service as screens
from app.screens import studio
from app.sponsors import service as sponsors
from app.timeutil import now_local, now_utc
from app.web.routes import admin, artes, auth, automacao, conteudo, controle, gc, painel, sistema, telas
from tests.conftest import (
    SENHA_OBS,
    SENHA_TESTE,
    act,
    csrf_from,
    eventually,
    login,
    make_token,
    make_user,
    prepare_obs,
)

PAGES = ["/", "/controle", "/telas", "/gc", "/noticias", "/patrocinadores", "/patrocinadores/novo", "/patrocinadores/1", "/artes",
         "/automacao", "/exibicoes", "/usuarios", "/usuarios/1", "/usuarios/2", "/tokens", "/auditoria", "/sistema", "/conta",
         "/painel/estado", "/painel/automacao", "/painel/primeiros-passos", "/sistema/copia"]
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def picture(size=(320, 180), color="navy") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


PICTURE = picture()


def text(html: str) -> str:
    return re.sub(r"\s+", " ", BeautifulSoup(html, "html.parser").get_text(" "))


def audited(action: str) -> list[AuditLog]:
    with db_session() as session:
        return session.query(AuditLog).filter_by(action=action).all()


def fill(client) -> None:
    """Um pouco de tudo, para as páginas terem o que mostrar."""
    make_user("joana", "operador", ["ver_estado", "noticias"])
    make_token(1, "Assistente", ["ver_estado"])
    sponsor = sponsors.create_sponsor({"name": "Ótica <Exemplo>", "material_type": "card", "active": True, "duration_s": "7,5"})
    sponsors.set_aside(sponsor.id, "O logo não abriu.")
    with db_session() as session:
        session.add(NewsItem(guid="1", title="Ponte <nova>", link="https://portal.exemplo.test/1", published_at=now_utc(),
                             image_url="", categories=[]))
        session.add(DisplayLog(kind="patrocinador", sponsor_id=sponsor.id, sponsor_name=sponsor.name, item_title="=cmd()",
                               trigger="manual", result="falhou", reason="O logo não abriu.", duration_s=1.5))
    assert act(client, "/artes/enviar", files={"arquivo": ("a.png", picture(), "image/png")}).startswith("ok")


# ------------------------------------------------------------------- entrada
def test_login_errado(app_client):
    make_user("diretora", "superadmin")
    response = login(app_client, "diretora", "senha-errada-123")
    assert response.status_code == 401
    assert "incorretos" in response.text


def test_login_exige_csrf(app_client):
    make_user("diretora", "superadmin")
    app_client.get("/login")
    response = app_client.post("/login", data={"usuario": "diretora", "senha": SENHA_TESTE, "csrf": "x" * 30})
    assert response.status_code == 400


def test_sem_sessao_vai_para_o_login_e_depois_volta(app_client):
    response = app_client.get("/exibicoes?tipo=noticia", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=/exibicoes%3Ftipo%3Dnoticia"


@pytest.mark.parametrize("target", ["https://outro.exemplo.test/", "//outro.exemplo.test/", "/\\outro.exemplo.test/"])
def test_login_nao_manda_para_outro_site(app_client, target):
    make_user("diretora", "superadmin")
    page = app_client.get("/login", params={"next": target})
    response = app_client.post("/login", data={"usuario": "diretora", "senha": SENHA_TESTE, "csrf": csrf_from(page.text),
                                               "next": target}, follow_redirects=False)
    assert response.headers["location"] == "/painel/primeira-pagina"


def test_sair(panel):
    left = panel.post("/sair", data={"csrf": csrf_from(panel.get("/").text)})
    assert left.url.path == "/login"
    assert panel.get("/", follow_redirects=False).status_code == 303


# ------------------------------------------------------------------- páginas
def test_todas_as_paginas_abrem(panel):
    fill(panel)
    for _ in range(2):  # com o OBS conectado e depois com ele fechado
        for path in PAGES:
            response = panel.get(path)
            assert response.status_code == 200, (path, response.text[:500])
            assert "None" not in text(response.text), path
        panel.portal.call(panel.services.obs.stop)


def test_com_o_obs_sem_responder_nao_diz_que_a_gravacao_parou(panel, simulator):
    assert "Gravação parada" in text(panel.get("/").text)
    simulator.close()
    panel.portal.call(eventually, lambda: not panel.services.obs.state.connected)
    page = text(panel.get("/").text)
    assert "Sem notícia: o OBS não está respondendo" in page and "Gravação sem notícia" in page


def test_nome_com_html_nao_vira_html(panel):
    fill(panel)
    assert "<exemplo>" not in panel.get("/patrocinadores").text.lower()
    assert "<nova>" not in panel.get("/noticias").text


def test_cabecalhos_de_seguranca(panel):
    response = panel.get("/")
    assert response.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "no-store"
    assert "access-control-allow-origin" not in response.headers


def test_pedido_gigante_e_cortado_antes_de_encher_a_memoria(app_client):
    def hidden_size():  # sem Content-Length
        yield from (b"&a=" + b"x" * 100_000 for _ in range(MAX_BODY // 100_000 + 1))

    form = {"Content-Type": "application/x-www-form-urlencoded"}
    for path in ("/login", "/sair", "/oauth/authorize", "/oauth/token", "/oauth/revoke", "/oauth/register", "/mcp"):
        assert app_client.post(path, content=b"x" * (MAX_BODY + 1), headers=form).status_code == 413, path
        # o /mcp confere o token antes de ler o pedido
        assert app_client.post(path, content=hidden_size(), headers=form).status_code == (401 if path == "/mcp" else 413), path


@pytest.mark.parametrize(("path", "status", "expected"), [
    ("/nao-existe", 404, "não existe"),
    ("/usuarios/abc", 404, "não existe"),
    ("/patrocinadores/7/upload", 405, "botões do painel"),
    ("/noticias", 500, "A automação continua funcionando"),
])
def test_pagina_de_erro_em_portugues(panel, monkeypatch, path, status, expected):
    def breaks(*_args):
        raise RuntimeError("defeito inesperado")

    monkeypatch.setattr("app.ops.news_list", breaks)
    monkeypatch.setattr(panel._transport, "raise_server_exceptions", False)
    response = panel.get(path, headers={"Accept": "text/html"})
    assert response.status_code == status
    assert expected in response.text and "Voltar ao início" in response.text
    assert "defeito inesperado" not in response.text  # o detalhe fica no log
    assert panel.get(path, headers={"Accept": "application/json"}).json()["detail"]


def test_saude_sem_login_nao_conta_nada_de_dentro(app_client, env):
    response = app_client.get("/saude")
    data = response.json()
    assert data["status"] == "ok" and data["obs"] == {"conectado": True} and data["automacao"] == "DESLIGADO"
    assert str(env.data_dir) not in response.text and str(env.obs_port) not in response.text


def test_aviso_vem_do_sistema_e_nao_do_endereco(panel):
    """Um link mandado por outra pessoa não consegue escrever um aviso dentro do painel."""
    assert "ligue para este número" not in panel.get("/?ok=ligue para este número&erro=ligue para este número").text
    assert act(panel, "/controle/cortar", {"cena": "CAM LADO"}).startswith("ok")
    assert BeautifulSoup(panel.get("/").text, "html.parser").select_one(".flash[role]") is None  # só aparece uma vez


# ---------------------------------------------------------------- permissões
PANEL = (admin, artes, auth, automacao, conteudo, controle, gc, painel, sistema, telas)
FREE = {"/", "/login", "/sair", "/conta", "/conta/senha", "/painel/primeira-pagina"}


def test_sem_permissao_nada_abre(app_client):
    """Toda rota do painel, de hoje ou futura, precisa recusar quem não tem permissão nenhuma."""
    make_user("visita", "operador", [])
    login(app_client, "visita")
    assert app_client.get("/").url.path == "/conta"
    csrf, checked = csrf_from(app_client.get("/conta").text), 0
    routes = [route for module in PANEL for route in module.router.routes if route.path not in FREE]
    for route in routes:
        if route.path.startswith(("/enviar/", "/ver-arte/")):  # abertas pelo código do link
            continue
        path = re.sub(r"\{\w+\}", "1", route.path)
        for method in route.methods:
            response = app_client.request(method, path, data={"csrf": csrf} if method == "POST" else None,
                                          follow_redirects=False)
            assert response.status_code == 403, (method, path)
            checked += 1
    assert checked > 60


def test_operador_so_ve_o_que_pode(app_client):
    make_user("cameraman", "operador", ["cortar_cameras"])
    page = app_client.get(login(app_client, "cameraman").headers["location"])
    assert page.url.path == "/controle"
    menu = BeautifulSoup(page.text, "html.parser").select_one("nav").get_text()
    assert "Controle" in menu and "Sistema" not in menu and "Usuários" not in menu
    assert "Iniciar transmissão" not in page.text and 'name="volume"' not in page.text
    assert act(app_client, "/controle/cortar", {"cena": "CAM LADO"}).startswith("ok")


def test_acao_sem_csrf_e_recusada(panel):
    page = panel.post("/controle/cortar", data={"cena": "CAM LADO"})
    assert "expirado" in page.text
    assert panel.sim.scenes[panel.sim.program].name == "CAM FRENTE"
    buttons = [route.path for module in PANEL for route in module.router.routes
               if "POST" in route.methods and not route.path.startswith(("/login", "/sair", "/enviar/"))]
    assert len(buttons) >= 40
    for path in buttons:
        response = panel.post(re.sub(r"\{\w+\}", "7", path), data={"csrf": "x" * 32})
        assert "expirado" in response.text, path


def test_botao_com_a_sessao_vencida_volta_para_uma_pagina(app_client):
    response = app_client.post("/automacao/ligar", data={"csrf": "x"}, follow_redirects=False)
    assert response.headers["location"] == "/login?next=/"


# ------------------------------------------------------------------ controle
def test_corte_pelo_painel_e_auditado(panel):
    notice = act(panel, "/controle/cortar", {"cena": "CAM LADO", "transicao": "cut"})
    assert notice.startswith("ok") and "CAM LADO" in notice
    assert panel.sim.on_screen == "CAM LADO"
    row, = audited("cortar_para")
    assert row.username == "diretora" and row.result == "ok" and row.source == "painel"


def test_preview_so_com_o_modo_estudio(panel):
    assert "/controle/preview" not in panel.get("/controle").text
    assert act(panel, "/controle/preview", {"cena": "CAM LADO"}).startswith("erro")
    panel.sim.studio = True
    assert act(panel, "/controle/preview", {"cena": "CAM LADO"}).startswith("ok")
    assert "/controle/preview" in panel.get("/controle").text
    assert "CAM LADO" in text(panel.get("/painel/estado").text)


def test_som_e_fontes_pelo_painel(panel):
    sound = panel.sim.input("Áudio da mesa")
    assert act(panel, "/controle/audio", {"fonte": "Áudio da mesa", "volume": "-6,5"}).startswith("ok")
    assert round(20 * math.log10(sound.volume), 1) == -6.5
    assert act(panel, "/controle/audio", {"fonte": "Áudio da mesa", "ligado": "0"}).startswith("ok") and sound.muted
    assert act(panel, "/controle/audio", {"fonte": "Áudio da mesa", "volume": "alto"}).startswith("erro")
    webcam, scene = panel.sim.input("Webcam da frente"), panel.sim.scene("CAM FRENTE")
    assert act(panel, "/controle/fonte", {"cena": scene.uuid, "fonte": webcam.uuid, "mostrar": "0"}).startswith("ok")
    assert "Webcam da frente" not in panel.sim.shown_names()


def test_transmissao_e_gravacao_pelo_painel(panel):
    assert act(panel, "/controle/transmissao", {"acao": "iniciar"}).startswith("ok") and panel.sim.streaming
    assert act(panel, "/controle/gravacao", {"acao": "iniciar"}).startswith("ok") and panel.sim.recording
    page = text(panel.get("/controle").text)
    assert "Parar transmissão" in page and "Parar gravação" in page and "NO AR" in page
    assert act(panel, "/controle/transmissao", {"acao": "parar"}).startswith("ok") and not panel.sim.streaming
    assert act(panel, "/controle/gravacao", {"acao": "parar"}).startswith("ok") and not panel.sim.recording


def test_imagem_da_saida(panel):
    response = panel.get("/painel/snapshot.jpg")
    assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"


# ------------------------------------------------------------ modo automático
def test_botoes_do_modo_automatico(panel):
    assert act(panel, "/automacao/ligar").startswith("ok")
    assert "Ligado" in text(panel.get("/painel/automacao").text)
    assert act(panel, "/automacao/desligar").startswith("ok")
    assert act(panel, "/automacao/panico").startswith("ok")
    assert "Desligado" in text(panel.get("/painel/automacao").text)


def form_of(page: str, action: str) -> dict[str, list[str]]:
    """O que o navegador mandaria se a pessoa só apertasse o botão, sem mudar nada."""
    form = BeautifulSoup(page, "html.parser").find("form", action=action)
    sent: dict[str, list[str]] = {}
    for item in form.find_all(["input", "select", "textarea"]):
        if item.name == "select":
            chosen = item.find("option", selected=True) or item.find("option")
            value = chosen.get("value", chosen.get_text())
        elif item.name == "textarea":
            value = item.get_text()
        elif item["type"] in ("checkbox", "radio") and not item.has_attr("checked"):
            continue
        else:
            value = item.get("value", "")
        sent.setdefault(item["name"], []).append(value)
    return sent


def test_salvar_as_regras_sem_mexer_nao_muda_nada(panel):
    before = settings_store.automation()
    assert act(panel, "/automacao/config", form_of(panel.get("/automacao").text, "/automacao/config")).startswith("ok")
    assert settings_store.automation() == before


def test_salvar_regras(panel):
    data = form_of(panel.get("/automacao").text, "/automacao/config") | {
        "bloco_minutos": "30", "noticia_offset_min": "2,5", "transicao_entrada_tipo": "cut", "transicao_saida_duracao_ms": "800",
        "feeds": "https://portal.exemplo.test/feed\n\n https://portal.exemplo.test/outro "}
    del data["patrocinador_ativo"]  # desmarcado
    assert act(panel, "/automacao/config", data).startswith("ok")
    cfg = settings_store.automation()
    assert (cfg.bloco_minutos, cfg.noticia_offset_min, cfg.noticia_ativa, cfg.patrocinador_ativo) == (30, 2.5, True, False)
    assert cfg.transicao_entrada.tipo == "cut" and cfg.transicao_saida.duracao_ms == 800
    assert cfg.feeds == ["https://portal.exemplo.test/feed", "https://portal.exemplo.test/outro"]
    # um valor fora da faixa: nada é salvo
    assert act(panel, "/automacao/config", data | {"bloco_minutos": "1", "noticia_duracao_s": "33"}).startswith("erro")
    assert settings_store.automation() == cfg


def test_escolher_cameras(panel):
    panel.portal.call(scenes.prepare, panel.services.obs)
    page = panel.get("/automacao").text
    front, side = panel.sim.scene("CAM FRENTE").uuid, panel.sim.scene("CAM LADO").uuid
    offered = {box["value"] for box in BeautifulSoup(page, "html.parser").find_all("input", attrs={"name": "cameras"})}
    assert offered == {front, side}  # as cenas do sistema não são oferecidas como câmera
    assert "Marque" in act(panel, "/automacao/cameras")
    assert "precisa ser uma das marcadas" in act(panel, "/automacao/cameras", {"cameras": [front], "camera_padrao": side})
    notice = act(panel, "/automacao/cameras", {"cameras": [front, side], "camera_padrao": side,
                                               f"janela_{front}": "Webcam da frente", f"janela_{side}": ""})
    assert notice == "ok: Câmeras salvas: CAM FRENTE, CAM LADO."
    roles = settings_store.roles()
    assert [c.uuid for c in roles.cameras] == [front, side] and roles.camera_padrao.nome == "CAM LADO"
    assert [c.janela.nome for c in roles.cameras] == ["Webcam da frente", ""]
    page = panel.get("/automacao").text
    assert act(panel, "/automacao/cameras", form_of(page, "/automacao/cameras")).startswith("ok")
    assert settings_store.roles() == roles


def test_camera_fora_do_obs_naquela_hora_continua_guardada(panel):
    """Com outra coleção de cenas aberta, salvar uma câmera nova apagava as da coleção de sempre."""
    front, side = panel.sim.scene("CAM FRENTE").uuid, panel.sim.scene("CAM LADO").uuid
    assert act(panel, "/automacao/cameras", {"cameras": [front, side], "camera_padrao": side,
                                             f"janela_{side}": "Webcam do lado"}).startswith("ok")
    before = settings_store.roles()
    del panel.sim.scenes[side]
    panel.portal.call(panel.services.obs.refresh)
    page = panel.get("/automacao").text
    assert "CAM LADO" in page and "não está no OBS agora" in page
    assert act(panel, "/automacao/cameras", form_of(page, "/automacao/cameras")).startswith("ok")
    assert settings_store.roles() == before
    form = form_of(page, "/automacao/cameras") | {"cameras": [front], "camera_padrao": front}
    assert act(panel, "/automacao/cameras", form).startswith("ok")
    assert [camera.nome for camera in settings_store.roles().cameras] == ["CAM FRENTE"]


# ----------------------------------------------------------- primeiros passos
def test_primeiros_passos_so_oferecem_o_que_a_pessoa_pode_fazer(app_client):
    make_user("joana", "operador", ["ver_estado", "automacao_config"])
    login(app_client, "joana")
    page = app_client.get("/painel/primeiros-passos").text
    assert "Medir agora" in page and "Escolher" in page and "/patrocinadores/novo" not in page
    app_client.portal.call(app_client.services.obs.stop)
    app_client.portal.call(app_client.services.obs._publish, ObsState(error="O OBS está fechado."))
    page = app_client.get("/painel/primeiros-passos").text
    assert "O OBS está fechado. No OBS, em Ferramentas" in page and "/sistema" not in page
    app_client.portal.call(app_client.services.obs._publish, ObsState(error="Feche e abra o OBS.", loading=True))
    page = app_client.get("/painel/primeiros-passos").text
    assert "Feche e abra o OBS." in page and "Ferramentas" not in page  # a conexão está certa: não é para mexer nela


def test_primeiros_passos_do_comeco_ao_fim(panel):
    def steps() -> dict[str, bool]:
        page = BeautifulSoup(panel.get("/painel/primeiros-passos").text, "html.parser")
        return {li.b.get_text(): "done" in li["class"] for li in page.select("li")}

    done = steps()
    assert done.pop("OBS conectado") and not any(done.values()) and len(done) == 6
    front = panel.sim.scene("CAM FRENTE").uuid
    act(panel, "/automacao/cameras", {"cameras": [front], "camera_padrao": front})
    assert act(panel, "/automacao/preparar-cenas?de=inicio").startswith("ok")
    assert act(panel, "/gc/colocar?de=inicio").startswith("ok")
    assert "GC (página)" in panel.sim.shown_names()
    panel.sim.levels["Áudio da mesa"] = 0.5
    assert act(panel, "/controle/medir-som?de=inicio").startswith("ok")
    sponsors.create_sponsor({"name": "Mercado Exemplo", "material_type": "card", "active": True})
    done = steps()
    assert done.pop("Modo automático ligado") is False and all(done.values()), done
    act(panel, "/automacao/ligar")
    assert "Primeiros passos" not in panel.get("/").text  # tudo pronto: o quadro sai da frente


def test_primeiros_passos_nao_dizem_que_esta_certo_o_que_nao_esta(panel):
    def step(title: str) -> tuple[bool, str]:
        page = BeautifulSoup(panel.get("/painel/primeiros-passos").text, "html.parser")
        [found] = [li for li in page.select("li") if li.b.get_text() == title]
        return "done" in found["class"], found.select_one(".muted").get_text()

    sponsors.create_sponsor({"name": "Ótica Exemplo", "material_type": "arquivo"})
    sponsors.create_sponsor({"name": "Padaria Exemplo", "material_type": "card", "valid_until": "2026-01-31"})
    assert step("Patrocinador cadastrado") == (
        False, "Nenhum pode entrar ainda. Fora do rodízio: Padaria Exemplo (fora da validade), Ótica Exemplo (sem arquivo).")
    sponsors.create_sponsor({"name": "Mercado Exemplo", "material_type": "card"})
    done, words = step("Patrocinador cadastrado")
    assert done and words.startswith("1 no rodízio. Fora do rodízio: Padaria")
    other = programs.save(None, {"name": "Outro programa", "slots": []})
    sponsors.create_sponsor({"name": "Só no outro", "material_type": "card", "program_ids": [other.id], "gap_min": 15})
    sponsors.create_sponsor({"name": "Só no card", "on_full": False})
    assert step("Patrocinador cadastrado")[1].startswith("2 no rodízio. 1 só nos cards das telas. Fora do rodízio: Padaria")
    rows = {row.a.get_text(): row.get_text(" ", strip=True) for row in
            BeautifulSoup(panel.get("/patrocinadores").text, "html.parser").select("table tr") if row.a}
    assert "só em Outro programa" in rows["Só no outro"] and "a cada 15 min" in rows["Só no outro"]
    assert "só nos cards" in rows["Só no card"] and "no rodízio" not in rows["Só no card"]

    engine = panel.services.engine
    act(panel, "/automacao/ligar")
    assert step("Modo automático ligado") == (True, "Ligado.")
    engine.mode = Mode.PAUSADO_MANUAL
    assert "Pausado: alguém trocou a cena" in step("Modo automático ligado")[1]
    engine.stuck = "o OBS está fechado"
    assert step("Modo automático ligado") == (False, "Erro: tentando voltar para a câmera: o OBS está fechado.")


@pytest.mark.parametrize("on_air", ["CAM FRENTE", "CAM LADO"])
def test_camera_sem_o_som_da_radio_tem_o_botao_que_resolve(panel, on_air):
    prepare_obs(panel)
    side = panel.sim.scene("CAM LADO")
    side.items = [i for i in side.items if i.source != panel.sim.input("Áudio da mesa").uuid]

    def steps() -> str:
        return text(panel.get("/painel/primeiros-passos").text)

    assert "Falta som" not in steps()  # só dá para saber medindo
    act(panel, "/controle/medir-som?de=inicio")
    assert "Falta som em: CAM LADO (sem Áudio da mesa)." in steps() and "Levar o som para CAM LADO" in steps()
    act(panel, "/controle/cortar", {"cena": on_air})  # com ela no ar, o som vem da câmera padrão
    assert act(panel, "/controle/levar-som?de=inicio", {"cena": "CAM LADO"}) == (
        "ok: Som da rádio colocado na cena 'CAM LADO': Áudio da mesa.")
    assert "Falta som" not in steps() and "Levar o som para CAM LADO" not in steps()


def test_trocar_as_cameras_pede_nova_medicao_do_som(panel):
    prepare_obs(panel)
    act(panel, "/controle/medir-som")
    assert "Som no ar" in panel.get("/painel/primeiros-passos").text
    settings_store.set_raw(settings_store.KEY_SOUND_CHECK, {"ok": True, "texto": "Som no ar: Mesa."})  # de outra versão
    assert "Som no ar" in panel.get("/painel/primeiros-passos").text
    front = panel.sim.scene("CAM FRENTE").uuid
    act(panel, "/automacao/cameras", {"cameras": [front], "camera_padrao": front})
    assert "Som no ar" not in panel.get("/painel/primeiros-passos").text


# ------------------------------------------------------------ telas e programas
@pytest.fixture
def shown(panel, pages):
    """Uma tela no ar com duas versões, e dois programas com cena."""
    prepare_obs(panel)
    for name in ("Ao vivo", "Feira"):
        panel.portal.call(studio.create_scene, panel.services, name)
        scene = panel.sim.scene(name)
        programs.save(None, {"name": name, "scene_uuid": scene.uuid, "scene_name": name, "is_default": name == "Ao vivo"})
    panel.portal.call(lambda: studio.create_screen(panel.services, "Feira", "Vitrine", studio.Place(),
                                                   checked=screens.check("<h1>primeira</h1>"), by="diretora"))
    panel.portal.call(lambda: studio.rewrite(panel.services, screens.by_name("Vitrine"),
                                             checked=screens.check("<h1>segunda</h1>"), note="cor nova"))
    return panel


def test_programas_e_telas_pelo_painel(shown):
    page = text(shown.get("/telas").text)
    assert "Agora: Ao vivo" in page and "Vitrine" in page and "cor nova" in page and "segunda" not in page
    feira = programs.find("Feira").id
    assert act(shown, "/telas/programa", {"programa": feira}).startswith("ok: Programa 'Feira' valendo")
    assert shown.sim.on_screen == "Feira" and "Agora: Feira" in text(shown.get("/telas").text)
    assert act(shown, "/telas/programa").startswith("ok: 'Feira' encerrado. Agora vale 'Ao vivo'.")
    assert shown.sim.on_screen == "Ao vivo"
    for on in (True, False):
        assert act(shown, "/telas/automatica", {"ligada": str(int(on))}).startswith("ok")
        assert settings_store.programs().troca_automatica is on
    screen = screens.by_name("Vitrine")
    assert act(shown, f"/telas/{screen.id}/restaurar", {"versao": "1"}).startswith("ok")
    assert "primeira" in screens.html_of(screens.by_name("Vitrine")) and screens.by_name("Vitrine").version == 3
    assert act(shown, "/telas/99/restaurar", {"versao": "1"}).startswith("erro")
    assert [row.result for row in audited("restaurar_tela")] == ["ok", "erro"]


def test_quem_cuida_dos_programas_nao_mexe_nas_telas(shown):
    make_user("produtora", "operador", ["programas"])
    shown.cookies.clear()
    login(shown, "produtora")
    page = shown.get("/telas").text
    assert "Começar agora" in page and "Voltar para esta" not in page
    csrf = csrf_from(shown.get("/conta").text)
    assert shown.post("/telas/1/restaurar", data={"csrf": csrf, "versao": "1"}).status_code == 403


# ------------------------------------------------------------------------ GC
def test_gc_pelo_painel(panel):
    prepare_obs(panel)
    data = {"visivel": "1", "letreiro": "1", "programa": "Manhã Exemplo", "apresentador": "Ana", "frase": "Bom dia"}
    assert act(panel, "/gc", data).startswith("ok")
    gc = settings_store.gc()
    assert gc.visivel and gc.letreiro and not gc.relogio and gc.programa == "Manhã Exemplo"
    assert panel.sim.vendor_events
    assert form_of(panel.get("/gc").text, "/gc")["programa"] == ["Manhã Exemplo"]


# ------------------------------------------------------------------- notícias
def test_celula_de_tabela_continua_celula():
    """Os botões e as etiquetas ficam num bloco dentro da célula: com `display: flex`, ela sai da coluna dela."""
    for file in Path("app/web/templates").glob("*.html"):
        assert not re.search(r'<td[^>]*class="[^"]*(actions|pill-list)', file.read_text(encoding="utf-8")), file.name


def test_noticias_pelo_painel(panel):
    fill(panel)
    news_id = 1
    assert act(panel, f"/noticias/{news_id}/bloquear").startswith("ok")
    assert "bloqueada" in text(panel.get("/noticias").text)
    assert act(panel, f"/noticias/{news_id}/desbloquear").startswith("ok")
    assert act(panel, "/noticias/99/bloquear").startswith("erro")
    assert act(panel, "/noticias/coletar").startswith("erro: A coleta falhou")  # sem internet no teste


# ------------------------------------------------------------- patrocinadores
def test_cadastro_de_patrocinador_com_arquivo(panel, env):
    page = panel.post("/patrocinadores/novo", data={
        "csrf": csrf_from(panel.get("/conta").text), "nome": "Ótica Exemplo", "tipo_material": "arquivo", "ativo": "1",
        "duracao_s": "7,5", "validade_inicio": "2026-12-01", "no_card": "1", "tela_cheia": "1"})
    assert re.fullmatch(r"/patrocinadores/\d+", page.url.path) and "Agora envie o vídeo ou a imagem" in page.text
    sponsor = sponsors.list_sponsors()[0]
    assert sponsor.duration_s == 7.5 and str(sponsor.valid_from) == "2026-12-01"
    back = f"/patrocinadores/{sponsor.id}"
    assert act(panel, f"{back}/upload") == "erro: Escolha um arquivo."
    files = {"material": ("fachada.png", picture(), "image/png"), "logo": ("logo.png", picture((50, 50)), "image/png")}
    assert act(panel, f"{back}/upload", files=files) == "ok: Enviado: material e logo."
    sponsor = sponsors.get_sponsor(sponsor.id)
    assert Path(sponsor.file_path).is_file() and env.media_dir in Path(sponsor.file_path).parents
    assert panel.get(f"{back}/logo").status_code == 200
    assert act(panel, back, form_of(panel.get(back).text, back)).startswith("ok")
    assert sponsors.get_sponsor(sponsor.id).duration_s == 7.5
    assert act(panel, f"{back}/ativo", {"ativo": "0"}).startswith("ok") and not sponsors.get_sponsor(sponsor.id).active
    assert act(panel, f"{back}/excluir").startswith("ok") and sponsors.list_sponsors() == []
    assert panel.get(back).status_code == 404


def test_cadastro_com_erro_volta_preenchido(panel):
    page = panel.post("/patrocinadores/novo", data={
        "csrf": csrf_from(panel.get("/conta").text), "nome": "Mercado Exemplo", "tipo_material": "cena", "cena": "",
        "telefone": "(66) 3500-0000"})
    assert 'role="alert"' in page.text and "Mercado Exemplo" in page.text and "(66) 3500-0000" in page.text
    assert sponsors.list_sponsors() == []


def test_onde_o_patrocinador_aparece_pelo_painel(panel):
    feira, manha = (programs.save(None, {"name": name}).id for name in ("Feira", "Manhã"))
    fields = {"csrf": csrf_from(panel.get("/conta").text), "nome": "Mercado Exemplo", "tipo_material": "card", "ativo": "1",
              "nivel": "master", "programas": [str(feira)]}
    page = panel.post("/patrocinadores/novo", data=fields)  # nem card nem tela cheia: volta com o que já estava marcado
    assert "Escolha onde o patrocinador aparece" in page.text
    again = form_of(page.text, "/patrocinadores/novo")
    assert again["programas"] == [str(feira)] and again["nivel"] == ["master"] and "no_card" not in again
    back = panel.post("/patrocinadores/novo", data=fields | {"tela_cheia": "1", "a_cada_min": "15"}).url.path
    sponsor = sponsors.list_sponsors()[0]
    where = (sponsor.level, sponsor.on_card, sponsor.on_full, sponsor.program_ids, sponsor.gap_min)
    assert where == ("master", False, True, [feira], 15)
    form = form_of(panel.get(back).text, back)
    assert act(panel, back, form).startswith("ok")  # salvar sem mexer não muda nada
    sponsor = sponsors.get_sponsor(sponsor.id)
    assert (sponsor.level, sponsor.on_card, sponsor.on_full, sponsor.program_ids, sponsor.gap_min) == where
    act(panel, back, form | {"no_card": "1", "programas": [str(feira), str(manha)], "a_cada_min": ""})
    sponsor = sponsors.get_sponsor(sponsor.id)
    assert (sponsor.on_card, sponsor.program_ids, sponsor.gap_min) == (True, [feira, manha], None)


def test_arquivo_de_patrocinador_grande_demais(panel, monkeypatch):
    sponsor = sponsors.create_sponsor({"name": "Mercado Exemplo", "material_type": "arquivo"})
    monkeypatch.setattr("app.web.routes.conteudo.MAX_UPLOAD", -1024 * 1024 + 500)
    files = {"material": ("video.mp4", b"x" * 5000, "video/mp4")}
    assert "grande demais" in act(panel, f"/patrocinadores/{sponsor.id}/upload", files=files)
    assert sponsors.get_sponsor(sponsor.id).file_path == ""


@pytest.mark.parametrize("field", ["material", "logo"])
@pytest.mark.parametrize("content", [b"\x00\x00\x00\x18ftypheic" + b"\x00" * 50, picture()[:60] + b"\x00" * 200, b"nada"])
def test_imagem_estragada_e_recusada_com_explicacao(panel, field, content):
    """Foto de iPhone renomeada para .jpg, arquivo cortado no meio..."""
    sponsor = sponsors.create_sponsor({"name": "Ótica Exemplo", "material_type": "card"})
    notice = act(panel, f"/patrocinadores/{sponsor.id}/upload", files={field: ("foto.jpg", content, "image/jpeg")})
    assert notice == f"erro: {field.capitalize()}: Não reconheci a imagem (arquivo estragado ou formato não aceito)."
    sponsor = sponsors.get_sponsor(sponsor.id)
    assert (sponsor.file_path, sponsor.logo_path) == ("", "")
    assert [row.result for row in audited("upload_patrocinador")] == ["erro"]


def test_o_que_deu_certo_no_envio_fica_mesmo_se_o_outro_falhar(panel):
    sponsor = sponsors.create_sponsor({"name": "Ótica Exemplo", "material_type": "arquivo"})
    files = {"material": ("loja.mp4", b"video" * 1000, "video/mp4"), "logo": ("logo.png", b"nada disso", "image/png")}
    page = panel.post(f"/patrocinadores/{sponsor.id}/upload", data={"csrf": csrf_from(panel.get("/conta").text)}, files=files)
    assert "Enviado: material." in page.text and "Logo: Não reconheci a imagem" in page.text
    assert Path(sponsors.get_sponsor(sponsor.id).file_path).read_bytes() == b"video" * 1000
    assert [row.result for row in audited("upload_patrocinador")] == ["ok", "erro"]


@pytest.mark.parametrize("name", ["loja.mp4", "loja.png"])
def test_disco_cheio_avisa_e_nao_deixa_resto(panel, monkeypatch, env, name):
    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    sponsor = sponsors.create_sponsor({"name": "Ótica Exemplo", "material_type": "arquivo"})
    monkeypatch.setattr("shutil.copyfileobj", full)
    monkeypatch.setattr(Image.Image, "save", full)
    content = b"video" if name.endswith("mp4") else PICTURE
    assert "o disco está cheio" in act(panel, f"/patrocinadores/{sponsor.id}/upload", files={"material": (name, content)})
    assert sponsors.get_sponsor(sponsor.id).file_path == ""
    assert not [p for p in env.media_dir.rglob("*") if p.is_file()]


async def test_patrocinador_excluido_durante_o_envio(env):
    sponsor = sponsors.create_sponsor({"name": "Ótica Exemplo"})

    class Video(io.BytesIO):
        def read(self, *args):
            sponsors.delete_sponsor(sponsor.id)
            return super().read(*args)

    with pytest.raises(sponsors.SponsorError, match="não encontrado"):
        await sponsors.save_material_file(sponsor.id, "loja.mp4", Video(b"video"), env.media_dir)


def test_patrocinador_que_e_uma_cena_sem_o_som_da_radio(panel):
    prepare_obs(panel)
    panel.sim.add_input("Banner", "image_source", panel.sim.add_scene("BANNER"))
    panel.portal.call(panel.services.obs.refresh)
    sponsor = sponsors.create_sponsor({"name": "Padaria Exemplo", "material_type": "cena", "scene_name": "BANNER"})
    page = panel.get(f"/patrocinadores/{sponsor.id}").text
    assert "Levar o som da rádio para a cena" in page
    assert act(panel, f"/patrocinadores/{sponsor.id}/som").startswith("ok")
    assert "Levar o som da rádio para a cena" not in panel.get(f"/patrocinadores/{sponsor.id}").text


# ------------------------------------------------------------------ exibições
def test_planilha_de_exibicoes(panel):
    fill(panel)
    response = panel.get("/exibicoes.csv")
    assert response.headers["content-type"].startswith("text/csv")
    assert response.content.startswith("\ufeff".encode())
    lines = response.content.decode("utf-8-sig").splitlines()
    assert lines[0].startswith("inicio;fim;tipo") and len(lines) == 2
    assert ";'=cmd();" in lines[1]  # não vira fórmula no Excel


def test_comprovante_conta_tudo_mesmo_quando_a_lista_e_cortada(panel, monkeypatch):
    monkeypatch.setattr("app.web.routes.admin.HISTORY_ROWS", 3)
    now = now_utc()
    with db_session() as session:
        session.add_all(DisplayLog(started_at=now - timedelta(minutes=n), kind="patrocinador", item_title=f"Item {n}",
                                   sponsor_id=1, result="exibido" if n < 9 else "falhou") for n in range(10))
        session.add(DisplayLog(started_at=now, kind="noticia", item_title="Notícia", result="exibido"))
    start = f"inicio={(now_local() - timedelta(days=2)).date()}"
    page = panel.get(f"/exibicoes?{start}&patrocinador=1").text
    assert "<b>10</b> registro(s)" in page and "exibido: 9" in page and "falhou: 1" in page
    assert "só as 3 mais recentes" in page and "Item 2" in page and "Item 3" not in page
    lines = panel.get(f"/exibicoes.csv?{start}&patrocinador=1").content.decode("utf-8-sig").splitlines()
    assert len(lines) == 11 and "Item 9;" in lines[1] and "Item 0;" in lines[-1]


HUGE = "99999999999999999999"


@pytest.mark.parametrize("address", [
    "/exibicoes?patrocinador=²", f"/exibicoes?patrocinador={HUGE}", "/exibicoes?fim=9999-12-31",
    "/exibicoes.csv?inicio=0001-01-01", "/auditoria?pagina=²", f"/auditoria?pagina={HUGE}", "/auditoria?pagina=-1"])
def test_endereco_digitado_errado_nao_da_erro(panel, address):
    assert panel.get(address).status_code == 200


@pytest.mark.parametrize(("url", "data"), [
    ("/tokens/novo", {"nome": "x", "validade_dias": HUGE}), ("/tokens/novo", {"nome": "x", "validade_dias": "sempre"}),
    ("/tokens/novo", {"nome": "x", "validade_dias": "0"}), ("/artes/1/usar", {"patrocinador": "²"}),
    ("/artes/1/usar", {"patrocinador": HUGE})])
def test_numero_impossivel_no_formulario_e_recusado(panel, url, data):
    assert act(panel, url, data).startswith("erro")
    with db_session() as session:
        assert session.query(PersonalToken).count() == 0  # senão sairia um token que nunca vence


# ------------------------------------------------------- cópia de segurança
def test_fazer_copia_agora(panel):
    page = panel.get("/sistema").text
    assert "Ainda não foi feita nenhuma" in page
    assert act(panel, "/sistema/copia").startswith("ok: Cópia de segurança feita.")
    assert "em dia" in panel.get("/sistema/copia").text
    health = panel.get("/saude")
    assert health.json()["copia_seguranca"]["situacao"] == "em_dia"
    assert str(panel.services.settings.data_dir) not in health.text  # esta página é pública
    [row] = audited("copia_seguranca")
    assert (row.username, row.result) == ("diretora", "ok")


def test_so_quem_cuida_do_sistema_mexe_na_copia(app_client):
    make_user("joana", "admin")
    login(app_client, "joana")
    csrf = csrf_from(app_client.get("/").text)
    assert app_client.get("/sistema/copia").status_code == 403
    for path in ("/sistema/copia", "/sistema/copia/pasta"):
        response = app_client.post(path, data={"csrf": csrf, "copia_segunda_pasta": "C:\\x"})
        assert response.status_code == 403
    assert not backup.database_copies(app_client.services.settings.data_dir / "copias")


def test_segunda_pasta_com_problema_aparece_e_some_quando_volta(panel, tmp_path):
    drive = tmp_path / "pendrive"
    saved = act(panel, "/sistema/copia/pasta", {"copia_segunda_pasta": f'"{drive}"'})  # o Windows copia com aspas
    assert saved.startswith("ok: Segunda pasta salva. Cópia de segurança feita.")
    assert "mesmo disco" in panel.get("/sistema").text  # o pendrive de mentira está no mesmo disco
    # o pendrive some
    (drive / backup.SECOND_NAME).rename(tmp_path / "guardada")
    drive.rmdir()
    drive.write_bytes(b"no lugar da pasta")
    assert act(panel, "/sistema/copia").startswith("erro") and "pendrive" in panel.get("/sistema").text
    assert panel.get("/saude").json()["copia_seguranca"]["situacao"] == "falhou"
    assert "Cópia de segurança" in panel.get("/painel/estado").text
    assert backup.database_copies(panel.services.settings.data_dir / "copias")  # a deste disco saiu mesmo assim
    # e volta
    drive.unlink()
    assert act(panel, "/sistema/copia").startswith("ok")
    assert "Cópia de segurança" not in panel.get("/painel/estado").text


@pytest.mark.parametrize(("folder", "message"), [
    ("Copia", "caminho completo"), ("{data}", "fora das pastas"), ("{media}\\artes", "fora das pastas"),
    ("{file}\\x", "Não consegui gravar")])
def test_segunda_pasta_ruim_e_recusada_na_hora(panel, tmp_path, folder, message):
    settings = panel.services.settings
    file = tmp_path / "arquivo.txt"
    file.write_bytes(b"x")
    text = folder.format(data=settings.data_dir, media=settings.media_dir, file=file)
    assert message in act(panel, "/sistema/copia/pasta", {"copia_segunda_pasta": text})
    assert settings_store.system().copia_segunda_pasta == ""


# ------------------------------------------------------------------- usuários
def test_criar_e_editar_usuario(panel):
    data = {"usuario": "Joana", "nome": "Joana Exemplo", "senha": "senha-da-joana-1", "papel": "operador",
            "permissoes": ["ver_estado", "noticias"]}
    assert act(panel, "/usuarios/novo", data).startswith("ok")
    with db_session() as session:
        joana = session.query(User).filter_by(username="joana").one()
    assert joana.permissions == ["noticias", "ver_estado"]
    page = f"/usuarios/{joana.id}"
    assert act(panel, page, form_of(panel.get(page).text, page) | {"permissoes": ["ver_estado"]}).startswith("ok")
    with db_session() as session:
        assert session.get(User, joana.id).permissions == ["ver_estado"]
    assert "pelo menos 10" in act(panel, "/usuarios/novo", data | {"usuario": "fraco", "senha": "123"})
    assert "não leva espaço" in act(panel, "/usuarios/novo", data | {"usuario": "João da Silva"})
    assert "senha-da-joana-1" not in json.dumps([[r.args, r.detail] for r in audited("criar_usuario")])


def test_salvar_o_proprio_usuario(panel):
    page = "/usuarios/1"
    assert act(panel, page, form_of(panel.get(page).text, page) | {"nome": "Diretora"}).startswith("ok")
    with db_session() as session:
        director = session.get(User, 1)
        assert (director.display_name, director.role, director.active) == ("Diretora", "superadmin", True)


def test_quem_edita_nao_tira_sem_querer_o_que_nao_ve(app_client):
    """Um operador que cuida de usuários só vê as permissões que tem: as outras do colega não podem sumir."""
    make_user("gerente", "operador", ["usuarios", "ver_estado"])
    colleague = make_user("colega", "operador", ["ver_estado", "gc"])
    login(app_client, "gerente")
    page = f"/usuarios/{colleague}"
    assert act(app_client, page, form_of(app_client.get(page).text, page)).startswith("ok")
    with db_session() as session:
        assert session.get(User, colleague).permissions == ["gc", "ver_estado"]


def test_desativar_derruba_a_sessao(panel):
    operator = make_user("joana", "operador", ["ver_estado"])
    other = TestClient(panel.app)
    login(other, "joana")
    assert other.get("/", follow_redirects=False).status_code == 200
    page = f"/usuarios/{operator}"
    data = form_of(panel.get(page).text, page)
    del data["ativo"]
    assert act(panel, page, data).startswith("ok")
    assert other.get("/", follow_redirects=False).status_code == 303


def test_senha_trocada_por_quem_administra_encerra_as_sessoes(panel):
    """Trocar a senha de alguém é o jeito de tirar quem entrou com ela."""
    joana, page = make_user("joana", "operador", ["ver_estado"]), "/usuarios/1"
    opened = {name: TestClient(panel.app) for name in ("joana", "diretora")}
    for name, client in opened.items():
        login(client, name)

    def inside(client) -> bool:
        return client.get("/conta", follow_redirects=False).status_code == 200

    of_joana = f"/usuarios/{joana}"
    assert act(panel, of_joana, form_of(panel.get(of_joana).text, of_joana)).startswith("ok")
    assert inside(opened["joana"])  # sem trocar a senha, ninguém cai
    form = form_of(panel.get(of_joana).text, of_joana) | {"nova_senha": "outra-senha-456"}
    assert act(panel, of_joana, form).startswith("ok")
    assert not inside(opened["joana"]) and inside(opened["diretora"])
    # a própria senha: caem os outros aparelhos, a sessão de quem trocou continua
    assert act(panel, page, form_of(panel.get(page).text, page) | {"nova_senha": "outra-senha-456"}).startswith("ok")
    assert inside(panel) and not inside(opened["diretora"])


def test_trocar_a_propria_senha(panel):
    data = {"atual": SENHA_TESTE, "nova": "outra-senha-456", "confirmacao": "outra-senha-456"}
    assert "incorreta" in act(panel, "/conta/senha", data | {"atual": "errada-errada"})
    assert "não são iguais" in act(panel, "/conta/senha", data | {"confirmacao": "diferente-789"})
    assert act(panel, "/conta/senha", data).startswith("ok")
    panel.cookies.clear()
    assert login(panel, "diretora").status_code == 401
    assert login(panel, "diretora", "outra-senha-456").status_code == 303


# --------------------------------------------------------------------- tokens
def test_token_aparece_uma_vez_e_funciona(panel):
    page = panel.post("/tokens/novo", data={"csrf": csrf_from(panel.get("/tokens").text), "nome": "Assistente"}).text
    raw = BeautifulSoup(page, "html.parser").select_one("#novo-token").get_text(strip=True)
    assert raw.startswith("obs_pat_") and raw not in panel.get("/tokens").text

    def status() -> int:
        return panel.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                          headers={**MCP_HEADERS, "Authorization": f"Bearer {raw}"}).status_code

    assert status() == 200
    with db_session() as session:
        token_id = session.query(PersonalToken).one().id
    assert act(panel, f"/tokens/{token_id}/revogar").startswith("ok")
    assert status() == 401


def test_token_restrito_precisa_de_pelo_menos_uma_permissao(panel):
    assert act(panel, "/tokens/novo", {"nome": "x", "restringir": "1"}).startswith("erro")
    with db_session() as session:
        assert session.query(PersonalToken).count() == 0


# -------------------------------------------------------------------- sistema
def test_senha_do_obs_nunca_aparece(panel):
    assert SENHA_OBS not in panel.get("/sistema").text
    data = {"obs_host": "", "obs_port": str(panel.services.settings.obs_port), "obs_password": "senha-errada-do-obs"}
    notice = act(panel, "/sistema/obs", data)
    assert notice.startswith("erro: Salvo, mas") and "senha" in notice.lower()
    page = panel.get("/sistema").text
    assert "senha-errada-do-obs" not in page and SENHA_OBS not in page
    assert act(panel, "/sistema/obs", data | {"obs_password": SENHA_OBS}).startswith("ok: Salvo. Conectado")
    assert act(panel, "/sistema/obs", data | {"obs_password": ""}).startswith("ok")  # em branco continua a mesma
    assert settings_store.system().obs_password == SENHA_OBS
    with db_session() as session:
        trail = json.dumps([[r.args, r.detail] for r in session.query(AuditLog)], ensure_ascii=False)
    assert "senha-errada-do-obs" not in trail and SENHA_OBS not in trail


def test_porta_errada_do_obs(panel):
    assert act(panel, "/sistema/obs", {"obs_port": "abc"}).startswith("erro: A porta")
    assert act(panel, "/sistema/obs", {"obs_port": "99999"}).startswith("erro: A porta")
    assert settings_store.system().obs_port is None


@pytest.mark.parametrize("host", ["http://127.0.0.1", "127.0.0.1:4455", "meu pc", "10.0.0.5/obs"])
def test_endereco_errado_do_obs_e_recusado(panel, host):
    notice = act(panel, "/sistema/obs", {"obs_host": host, "obs_port": "4455", "obs_password": "outra"})
    assert notice.startswith("erro: Endereço: escreva só o nome ou o IP do computador, sem http:// e sem a porta")
    saved = settings_store.system()
    assert (saved.obs_host, saved.obs_port, saved.obs_password) == ("", None, "") and settings_store.problems() == []


def test_endereco_publico(panel):
    assert act(panel, "/sistema/endereco", {"public_url": "http://obs.exemplo.test"}).startswith("erro")
    assert act(panel, "/sistema/endereco", {"public_url": "https://obs.exemplo.test/"}).startswith("ok")
    assert "https://obs.exemplo.test/mcp" in panel.get("/tokens").text
