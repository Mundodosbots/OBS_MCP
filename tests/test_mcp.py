"""Servidor MCP pela web, como o Claude usa: cada ferramenta contra o OBS de mentira."""

from __future__ import annotations

import base64
import html
import io
import json
from datetime import timedelta

import httpx
import pytest
from PIL import Image

from app import settings_store
from app.db.models import AuditLog, DisplayLog, NewsItem
from app.db.session import db_session
from app.mcp.registry import TOOLS
from app.sponsors import service as sponsors
from app.timeutil import now_utc
from tests.conftest import Gate, configure, eventually, fixture_bytes, login, make_token, make_user, prepare_obs

HEADERS = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080"><rect width="1920" height="1080" fill="#123"/></svg>'
PENDING = "AÇÃO PENDENTE"


def rpc(client, token: str | None, method: str, params: dict | None = None):
    headers = HEADERS | ({"Authorization": f"Bearer {token}"} if token else {})
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers=headers)


def call(client, token: str, name: str, arguments: dict | None = None) -> dict:
    response = rpc(client, token, "tools/call", {"name": name, "arguments": arguments or {}})
    assert response.status_code == 200, response.text
    return response.json()["result"]


def text_of(result: dict) -> str:
    return "\n".join(c["text"] for c in result["content"] if c["type"] == "text")


def tools_for(client, token: str) -> dict[str, dict]:
    return {t["name"]: t for t in rpc(client, token, "tools/list").json()["result"]["tools"]}


@pytest.fixture
def agent(app_client):
    """O sistema pronto para uso e um token de superadmin. `use(ferramenta, ...)` exige que dê certo e, nas de alto
    impacto, faz os dois passos."""
    prepare_obs(app_client)
    app_client.token = make_token(make_user("diretora", "superadmin"))

    def use(name: str, **arguments) -> str:
        result = call(app_client, app_client.token, name, arguments)
        if PENDING in text_of(result):
            result = call(app_client, app_client.token, name, arguments | {"confirmado": True})
        assert not result.get("isError"), f"{name}: {text_of(result)}"
        return text_of(result)

    app_client.use = use
    app_client.fails = lambda name, **arguments: _failure(app_client, name, arguments)
    return app_client


def _failure(client, name: str, arguments: dict) -> str:
    result = call(client, client.token, name, arguments)
    assert result.get("isError"), text_of(result)
    return text_of(result)


def test_auditoria_diz_o_que_foi_feito(agent):
    """Quem lê a auditoria quer a frase, e não o pacote de dados; e pode esconder quem só consultou."""
    agent.use("listar_cenas")
    agent.use("cadastrar_patrocinador", nome="Padaria São João", tela_cheia=False)
    assert login(agent, "diretora").status_code == 303
    everything, changes = agent.get("/auditoria").text, agent.get("/auditoria?mostrar=mudancas").text
    assert "listar_cenas" in everything and "listar_cenas" not in changes and '"Padaria São João"' in html.unescape(changes)
    with db_session() as session:
        row = session.query(AuditLog).filter_by(action="cadastrar_patrocinador").one()
        assert row.detail.startswith("Patrocinador 'Padaria São João' cadastrado") and "{" not in row.detail


# -------------------------------------------------------------------- acesso
def test_sem_token_devolve_401_com_metadados(app_client):
    response = rpc(app_client, None, "tools/list")
    assert response.status_code == 401
    assert 'resource_metadata="http://testserver/.well-known/oauth-protected-resource/mcp"' in \
        response.headers["www-authenticate"]
    assert rpc(app_client, "obs_pat_invalido", "tools/list").status_code == 401


def test_apresentacao(app_client):
    token = make_token(make_user("diretora", "superadmin"))
    result = rpc(app_client, token, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "teste", "version": "1.0"},
    }).json()["result"]
    assert result["serverInfo"]["name"] == "obs-agente"
    assert "ALTO IMPACTO" in result["instructions"]


def test_lista_respeita_as_permissoes(app_client):
    everything = tools_for(app_client, make_token(make_user("diretora", "superadmin")))
    some = tools_for(app_client, make_token(make_user("operador1", "operador", ["ver_estado", "cortar_cameras"])))
    assert set(everything) == set(TOOLS)
    assert {"estado_geral", "cortar_para"} <= set(some)
    assert not set(some) & {"iniciar_transmissao", "botao_panico", "funcao_obs", "cadastrar_patrocinador", "definir_texto"}
    assert everything["estado_geral"]["annotations"]["readOnlyHint"] is True
    assert everything["iniciar_transmissao"]["annotations"]["destructiveHint"] is True
    read_only = tools_for(app_client, make_token(1, permissions=["ver_estado"]))  # um token pode menos que o dono
    assert "cortar_para" not in read_only and "estado_geral" in read_only


def test_sem_permissao_e_auditado(app_client):
    token = make_token(make_user("operador1", "operador", ["ver_estado"]))
    result = call(app_client, token, "iniciar_transmissao")
    assert result["isError"] is True and "Sem permissão" in text_of(result)
    assert not app_client.sim.streaming
    with db_session() as session:
        row = session.query(AuditLog).filter_by(action="iniciar_transmissao").one()
        assert (row.result, row.source, row.username) == ("negado", "mcp", "operador1")


# --------------------------------------------------------------- confirmação
def test_alto_impacto_so_com_o_sim(agent):
    # confirmado=true sem ter perguntado antes não executa: devolve a pergunta
    first = call(agent, agent.token, "iniciar_transmissao", {"confirmado": True})
    assert PENDING in text_of(first) and first["structuredContent"]["status"] == "pendente"
    assert first["structuredContent"]["pergunta"] and not agent.sim.streaming
    done = call(agent, agent.token, "iniciar_transmissao", {"confirmado": True})
    assert not done.get("isError"), text_of(done)
    assert agent.sim.streaming
    # cada sim vale uma vez só
    assert PENDING in text_of(call(agent, agent.token, "parar_transmissao", {"confirmado": True}))
    assert agent.sim.streaming


def test_o_sim_nao_vale_para_outra_coisa(agent):
    agent.sim.add_scene("SOBRANDO")
    agent.sim.add_scene("OUTRA")
    call(agent, agent.token, "remover_cena", {"cena": "SOBRANDO"})
    assert PENDING in text_of(call(agent, agent.token, "remover_cena", {"cena": "OUTRA", "confirmado": True}))
    other = make_token(make_user("socio", "superadmin"))
    call(agent, agent.token, "remover_cena", {"cena": "OUTRA"})
    assert PENDING in text_of(call(agent, other, "remover_cena", {"cena": "OUTRA", "confirmado": True}))
    assert {s.name for s in agent.sim.scenes.values()} >= {"SOBRANDO", "OUTRA"}


def test_se_o_obs_mudou_depois_da_pergunta_pergunta_de_novo(agent):
    """O usuário disse sim para apagar "BANNER A". Se até lá ela sumiu, "banner" passa a ser outra cena."""
    banner = agent.sim.add_scene("BANNER A")
    asked = call(agent, agent.token, "remover_cena", {"cena": "banner"})["structuredContent"]["pergunta"]
    assert "BANNER A" in asked
    agent.sim.add_scene("BANNER B")
    del agent.sim.scenes[banner.uuid]
    again = call(agent, agent.token, "remover_cena", {"cena": "banner", "confirmado": True})
    assert PENDING in text_of(again) and "BANNER B" in again["structuredContent"]["pergunta"]
    assert "BANNER B" in {s.name for s in agent.sim.scenes.values()}
    done = call(agent, agent.token, "remover_cena", {"cena": "banner", "confirmado": True})  # sim para a pergunta nova
    assert not done.get("isError") and "BANNER B" not in {s.name for s in agent.sim.scenes.values()}


@pytest.mark.parametrize("tool", ["remover_cena", "remover_fonte"])
def test_o_sim_apaga_so_o_que_a_pergunta_citou(agent, tool):
    """Entre o sim ser aceito e o OBS receber o pedido, "banner" passa a ser outra coisa."""
    sim, store = agent.sim, agent.services.confirmations
    args = {tool.removeprefix("remover_"): "banner"}
    things = sim.scenes if tool == "remover_cena" else sim.inputs
    add = sim.add_scene if tool == "remover_cena" else lambda name: sim.add_input(name, "image_source")
    first, consume = add("BANNER A"), store.consume
    assert "BANNER A" in call(agent, agent.token, tool, args)["structuredContent"]["pergunta"]

    def changes_right_then(*args_: object) -> bool:
        accepted = consume(*args_)
        del things[first.uuid]
        add("BANNER B")
        return accepted

    store.consume = changes_right_then
    done = call(agent, agent.token, tool, args | {"confirmado": True})
    assert done["isError"] is True and "Não existe" in text_of(done)
    assert "BANNER B" in {thing.name for thing in things.values()}


def test_pergunta_do_pedido_avancado_traz_nomes(agent):
    """Identificadores do OBS não dizem nada a quem vai responder sim ou não."""
    camera = agent.sim.scene("CAM FRENTE")
    item = next(i for i in camera.items if i.source == agent.sim.input("Webcam da frente").uuid)
    asked = call(agent, agent.token, "funcao_obs", {"pedido": "RemoveSceneItem", "dados": {
        "sceneUuid": camera.uuid, "sceneItemId": item.id}})["structuredContent"]["pergunta"]
    assert "CAM FRENTE" in asked and "Webcam da frente" in asked
    missing = call(agent, agent.token, "funcao_obs", {"pedido": "RemoveSceneItem", "dados": {
        "sceneUuid": camera.uuid, "sceneItemId": 999}})
    assert PENDING in text_of(missing)  # quem diz que não existe é o OBS, na hora de executar


@pytest.mark.parametrize("output", ["a transmissão", "a gravação"])
def test_com_alguem_vendo_mexer_no_ar_so_com_o_sim(agent, output):
    """Parado, o Claude faz direto. Com a transmissão ou a gravação ligada, o que aparece só muda com o sim."""
    sim = agent.sim
    title = sim.add_input("Título", "text_gdiplus", sim.scene("CAM FRENTE"), text="Bom dia")
    sim.add_input("Foto", "image_source", sim.scene("CAM FRENTE"), file="")
    video = sim.add_input("Vinheta", "ffmpeg_source", sim.scene("CAM FRENTE"), local_file="C:/v.mp4")
    draft = sim.add_input("Rascunho", "text_gdiplus", sim.scene("CAM LADO"), text="")
    with db_session() as session:
        session.add(NewsItem(guid="1", title="Ponte nova", link="https://portal.exemplo.test/1", published_at=now_utc()))
    padaria = sponsors.create_sponsor({"name": "Padaria Exemplo", "material_type": "card", "active": True})
    agent.use("por_gc_na_cena")
    changes = [
        ("cortar_para", {"cena": "cam lado"}, "pôr no ar a cena 'CAM LADO'"),
        ("mostrar_fonte", {"cena": "CAM FRENTE", "fonte": "título", "visivel": False}, "esconder 'Título' na cena 'CAM FRENTE'"),
        ("definir_texto", {"fonte": "título", "texto": "Boa tarde"}, "escrever «Boa tarde» em 'Título'"),
        ("definir_imagem", {"fonte": "Foto", "imagem": ""}, "tirar a imagem de 'Foto'"),
        ("controlar_midia", {"fonte": "Vinheta", "acao": "parar"}, "parar 'Vinheta'"),
        ("ajustar_audio", {"fonte": "vinheta", "volume_db": -10, "ligado": False}, "pôr o volume em -10 dB e DESLIGAR o som de"),
        ("levar_som_para_cena", {"cena": "CAM FRENTE"}, "som da rádio que falta na cena 'CAM FRENTE'"),
        ("por_gc_na_cena", {}, "pôr o GC por cima de todas as câmeras"),
        ("por_gc_na_cena", {"cena": "frente"}, "pôr o GC por cima na cena 'CAM FRENTE'"),
        ("configurar_gc", {"programa": "Manhã", "relogio": False}, "desligar o relógio, pôr o nome do programa como «Manhã»"),
        ("inserir_noticia_agora", {}, "a notícia «Ponte nova»"),
        ("inserir_patrocinador_agora", {"id": padaria.id}, "o patrocinador 'Padaria Exemplo'"),
    ]
    agent.use("iniciar_transmissao" if output == "a transmissão" else "iniciar_gravacao")
    for name, arguments, words in changes:
        asked = call(agent, agent.token, name, arguments)
        assert PENDING in text_of(asked), f"{name}: {text_of(asked)}"
        question = asked["structuredContent"]["pergunta"]
        assert words in question and f"com {output} ligada" in question, question
    assert sim.on_screen == "CAM FRENTE" and title.settings["text"] == "Bom dia" and not video.muted
    assert {"Título", "GC (página)"} <= set(sim.shown_names()) and settings_store.gc().relogio
    # o que está errado aparece antes de perguntar, e o que ninguém está vendo muda direto
    assert "notícia não encontrada" in agent.fails("inserir_noticia_agora", id=99)
    assert "patrocinador não encontrado" in agent.fails("inserir_patrocinador_agora", id=99)
    assert PENDING not in text_of(call(agent, agent.token, "definir_texto", {"fonte": "Rascunho", "texto": "Olá"}))
    assert draft.settings["text"] == "Olá"
    # com o sim, faz
    agent.use("definir_texto", fonte="título", texto="Boa tarde")
    assert title.settings["text"] == "Boa tarde"
    agent.use("cortar_para", cena="cam lado")
    assert sim.on_screen == "CAM LADO"
    assert PENDING not in text_of(call(agent, agent.token, "cortar_para", {"cena": "CAM LADO"}))  # já está no ar: nada muda


def test_parado_faz_direto(agent):
    title = agent.sim.add_input("Título", "text_gdiplus", agent.sim.scene("CAM FRENTE"), text="Bom dia")
    for name, arguments in (("definir_texto", {"fonte": "Título", "texto": "Boa tarde"}), ("por_gc_na_cena", {}),
                            ("configurar_gc", {"programa": "Manhã"}), ("cortar_para", {"cena": "CAM LADO"})):
        done = call(agent, agent.token, name, arguments)
        assert not done.get("isError") and PENDING not in text_of(done), f"{name}: {text_of(done)}"
    assert title.settings["text"] == "Boa tarde" and agent.sim.on_screen == "CAM LADO"


def test_argumentos_invalidos_em_portugues(agent):
    assert "Argumentos inválidos" in agent.fails("ajustar_audio", fonte="Áudio da mesa", volume_db=12)
    assert "Argumentos inválidos" in agent.fails("cortar_para")
    assert "desconhecida" in agent.fails("nao_existe")


# ------------------------------------------------------------- cada ferramenta
def test_todas_as_ferramentas_funcionam(agent):
    """Um dia de trabalho com o Claude. No fim, confere que nenhuma ferramenta ficou de fora."""
    sim, used, original = agent.sim, set(), agent.use

    def use(name: str, **arguments) -> str:
        used.add(name)
        return original(name, **arguments)

    sim.levels["Áudio da mesa"] = 0.5
    camera = sim.scene("CAM FRENTE")
    sim.add_input("Título", "text_gdiplus", camera, text="Bom dia")
    sim.add_input("Foto", "image_source", camera, file="")
    video = sim.add_input("Vinheta", "ffmpeg_source", camera, local_file="C:/v.mp4")
    sim.videos["C:/v.mp4"] = 30.0

    # olhar
    state = json.loads(use("estado_geral"))
    assert state["program"]["cena"] == "CAM FRENTE" and state["obs"]["conectado"] and state["modo_automatico"]
    scenes = {s["nome"]: s for s in json.loads(use("listar_cenas"))["cenas"]}
    assert scenes["CAM FRENTE"]["papel"] == "camera" and scenes["NOTICIA AUTO"]["papel"] == "noticia"
    sources = {s["nome"]: s for s in json.loads(use("listar_fontes"))["fontes"]}
    assert sources["Título"]["texto"] == "Bom dia" and "volume_db" in sources["Áudio da mesa"]
    shot = call(agent, agent.token, "capturar_imagem", {"cena_ou_fonte": "CAM LADO"})
    picture = next(c for c in shot["content"] if c["type"] == "image")
    assert Image.open(io.BytesIO(base64.b64decode(picture["data"]))).width > 100
    use("capturar_imagem")
    assert "Áudio da mesa" in use("medir_som", segundos=0.5)
    assert "nivel" in use("saude_transmissao")

    # cena no ar
    assert "CAM LADO" in use("cortar_para", cena="cam lado") and sim.on_screen == "CAM LADO"
    use("cortar_para", cena="CAM FRENTE", transicao="fade", duracao_ms=60)
    use("funcao_obs", pedido="SetStudioModeEnabled", dados={"studioModeEnabled": True})
    use("colocar_preview", cena="CAM LADO")
    agent.portal.call(eventually, lambda: sim.scenes[sim.preview].name == "CAM LADO")
    use("funcao_obs", pedido="SetStudioModeEnabled", dados={"studioModeEnabled": False})
    assert json.loads(use("escolher_transicao", nome="esmaecer", duracao_ms=500))["duracao_ms"] == 500
    agent.portal.call(eventually, lambda: sim.transition == "Esmaecer")
    use("escolher_transicao", nome="Cortar")

    # fontes, som e layouts
    use("definir_texto", fonte="Título", texto="Boa tarde")
    assert sim.input("Título").settings["text"] == "Boa tarde"
    use("mostrar_fonte", cena="CAM FRENTE", fonte="Título", visivel=False)
    assert "Título" not in sim.shown_names()
    use("controlar_midia", fonte="Vinheta", acao="reiniciar")
    use("ajustar_audio", fonte="Vinheta", volume_db=-10, ligado=False)
    assert video.muted
    side = sim.scene("CAM LADO")
    side.items = [i for i in side.items if i.source != sim.input("Áudio da mesa").uuid]
    assert "CAM LADO" in use("medir_som", segundos=0.5)  # avisa que ela ficaria muda
    use("levar_som_para_cena", cena="CAM LADO")
    assert sim.input("Áudio da mesa").uuid in {i.source for i in side.items}
    use("preparar_cenas")
    use("por_gc_na_cena")
    assert "GC (página)" in sim.shown_names()
    use("configurar_gc", programa="Manhã Exemplo", frase="Bom dia")
    assert settings_store.gc().programa == "Manhã Exemplo"

    # artes e patrocinadores
    link = use("pedir_imagem", motivo="logo do Mercado Exemplo").split("Link de envio: ")[1].split()[0]
    file = io.BytesIO()
    Image.new("RGB", (300, 300), "white").save(file, "PNG")
    sent = agent.post("/enviar/" + link.rsplit("/", 1)[1], files={"arquivo": ("logo.png", file.getvalue(), "image/png")})
    assert sent.status_code == 200, sent.text
    logo = json.loads(use("listar_artes"))["artes"][0]["id"]
    use("ver_arte", id=logo)
    use("criar_arte", nome="Oferta", svg=SVG)
    use("ajustar_imagem", id=logo, enquadramento="fundo_desfocado")
    art = json.loads(use("listar_artes"))["artes"][0]["id"]
    use("definir_imagem", fonte="Foto", imagem=f"arte:{art}")
    assert sim.input("Foto").settings["file"]
    use("usar_layout", layout="noticia", campos={"titulo": "Teste"}, cena="AVULSA")
    assert "Áudio da mesa" in {sim.inputs[i.source].name for i in sim.scene("AVULSA").items if i.source in sim.inputs}
    created = json.loads(use("cadastrar_patrocinador", nome="Mercado Exemplo", tipo_material="arquivo"))
    sponsor = created["patrocinador"]["id"]
    assert "Falta a arte" in created["mensagem"]
    use("usar_arte_no_patrocinador", arte_id=art, patrocinador_id=sponsor)
    use("editar_patrocinador", id=sponsor, frase="Preço baixo")
    use("ativar_desativar_patrocinador", id=sponsor, ativo=True)
    sponsors.set_aside(sponsor, "A imagem não abriu.")
    assert "com defeito" in use("listar_patrocinadores")
    use("tentar_patrocinador_de_novo", id=sponsor)
    assert json.loads(use("listar_patrocinadores"))["proximo_no_rodizio"] == "Mercado Exemplo"

    # notícias e modo automático
    configure(**{"transicao_entrada": {"tipo": "cut"}, "transicao_saida": {"tipo": "cut"}})
    with db_session() as session:
        session.add(NewsItem(guid="1", title="Ponte nova", link="https://portal.exemplo.test/1", image_url="https://x.test/a.jpg",
                             published_at=now_utc() - timedelta(minutes=5)))
    agent.services.collector._transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, content=fixture_bytes("destaques_feed.xml")))
    assert "Coleta feita" in use("buscar_noticias")
    news = json.loads(use("listar_noticias"))["noticias"][0]["id"]
    use("bloquear_noticia", id=news)
    use("desbloquear_noticia", id=news)
    engine = agent.services.engine
    for name, scene in (("inserir_noticia_agora", "NOTICIA AUTO"), ("inserir_patrocinador_agora", "PATROCINIO AUTO")):
        gate = engine.airing.sleep = Gate()
        use(name)
        agent.portal.call(eventually, lambda: gate.waiting)  # noqa: B023
        assert sim.on_screen == scene
        agent.portal.call(gate.release)
        agent.portal.call(eventually, lambda: engine.current is None and not engine.busy)
        assert sim.on_screen == "CAM FRENTE"
    assert json.loads(use("historico_exibicoes"))["resumo"] == {"exibido": 2}
    asked = json.loads(use("escolher_cameras", cameras=[{"cena": "cam lado", "imagem": "Webcam da frente"}, {"cena": "CAM FRENTE"}],
                           padrao="cam frente"))
    assert asked["cameras"][0] == {"cena": "CAM LADO", "imagem": "Webcam da frente"} and asked["padrao"] == "CAM FRENTE"
    assert "precisa estar na lista" in agent.fails("escolher_cameras", cameras=[{"cena": "CAM LADO"}], padrao="CAM FRENTE")
    assert "cena do sistema" in agent.fails("escolher_cameras", cameras=[{"cena": "GC"}])
    assert json.loads(use("escolher_cameras"))["cameras"] == asked["cameras"]  # sem lista, só mostra
    use("configurar_automacao", alteracoes={"noticia_duracao_s": 25})
    assert settings_store.automation().noticia_duracao_s == 25
    use("ligar_modo_automatico")
    assert json.loads(use("modo_automatico_status"))["estado"] == "LIGADO"
    use("desligar_modo_automatico")
    use("botao_panico")
    use("remover_arte", id=art)
    use("remover_patrocinador", id=sponsor)
    assert json.loads(use("listar_patrocinadores"))["patrocinadores"] == []
    done = json.loads(use("ver_auditoria", acao="remover_", limite=5))["registros"]
    assert [(row["quem"], row["acao"], row["resultado"]) for row in done] == [
        ("diretora", f"remover_{what}", result) for what in ("patrocinador", "arte") for result in ("ok", "pendente")]
    for with_reads in (False, True):
        shown = {row["acao"] for row in json.loads(use("ver_auditoria", limite=200, com_consultas=with_reads))["registros"]}
        assert ("listar_cenas" in shown) is with_reads and "cortar_para" in shown

    # transmissão, gravação e limpeza
    for begin, end, field in (("iniciar_transmissao", "parar_transmissao", "streaming"),
                              ("iniciar_gravacao", "parar_gravacao", "recording")):
        use(begin)
        assert getattr(sim, field)
        use(end)
        assert not getattr(sim, field)
    use("mostrar_fonte", cena="CAM FRENTE", fonte="Vinheta", visivel=False)  # no ar, ele recusa apagar
    lado = sim.scene("CAM LADO")
    for scene in (lado, sim.add_group("Vinhetas", lado)):
        sim.add_item(scene, sim.input("Vinheta").uuid)
    use("remover_fonte", fonte="Vinheta")  # só o pedido de apagar a deixaria nas cenas que não estão aparecendo
    assert "Vinheta" not in {source.name for source in sim.inputs.values()}
    use("remover_cena", cena="AVULSA")
    assert "AVULSA" not in {s.name for s in sim.scenes.values()}
    assert "32.2.2" in use("funcao_obs", pedido="GetVersion")

    # as de telas e programas: test_mcp_telas.py; as que precisam da internet: test_artes.py
    others = {tool.name for tool in TOOLS.values() if tool.handler.__module__.endswith((".telas", ".programas"))}
    assert set(TOOLS) - used - others == {"importar_arte_url", "receber_arquivos"}
    with db_session() as session:
        assert {row.action for row in session.query(AuditLog).filter_by(source="mcp")} >= used


def test_com_o_obs_fechado_tudo_responde_com_o_motivo(agent):
    agent.portal.call(agent.services.obs.stop)
    agent.portal.call(agent.services.obs._publish, type(agent.services.obs.state)(error="O OBS está fechado."))
    assert json.loads(agent.use("estado_geral"))["obs"] == {"conectado": False, "erro": "O OBS está fechado."} | {
        k: v for k, v in json.loads(agent.use("estado_geral"))["obs"].items() if k not in ("conectado", "erro")}
    assert "Guardado" in agent.use("configurar_gc", programa="Manhã Exemplo")  # vai para a tela quando o OBS abrir
    assert settings_store.gc().programa == "Manhã Exemplo"
    for name, arguments in (("cortar_para", {"cena": "CAM LADO"}), ("listar_cenas", {}), ("preparar_cenas", {}),
                            ("definir_texto", {"fonte": "x", "texto": "y"}), ("medir_som", {}), ("saude_transmissao", {})):
        assert "O OBS está fechado." in agent.fails(name, **arguments), name


# -------------------------------------------------------------------- travas
def test_pedido_avancado_nao_passa_pela_politica(agent):
    before = len(agent.sim.requests)
    for request in ("GetStreamServiceSettings", "SetStreamServiceSettings", "SetProfileParameter", "CallVendorRequest",
                    "SaveSourceScreenshot", "SetPersistentData"):
        assert "não é permitido" in agent.fails("funcao_obs", pedido=request, confirmado=True)
    assert {name for name, _ in agent.sim.requests[before:]} <= {name for name, _ in agent.sim.requests[:before]}


def test_pedido_que_muda_algo_pergunta_antes(agent):
    result = call(agent, agent.token, "funcao_obs", {"pedido": "SetInputMute", "dados": {
        "inputName": "Áudio da mesa", "inputMuted": True}})
    assert PENDING in text_of(result) and not agent.sim.input("Áudio da mesa").muted
    agent.use("funcao_obs", pedido="SetInputMute", dados={"inputName": "Áudio da mesa", "inputMuted": True})
    assert agent.sim.input("Áudio da mesa").muted


def test_senha_da_camera_ip_nao_sai_do_servidor(agent):
    """Uma câmera IP guarda usuário e senha no endereço: o Claude e a auditoria não podem ver."""
    url = "rtsp://admin:SEGREDO@camera.exemplo.test:554/cam"
    agent.sim.add_input(f"Câmera {url}", "ffmpeg_source", agent.sim.scene("CAM LADO"), input=url, is_local_file=False)
    outputs = [agent.use(name) for name in ("estado_geral", "listar_cenas", "listar_fontes")]
    outputs.append(agent.use("funcao_obs", pedido="GetInputList"))
    outputs.append(agent.use("funcao_obs", pedido="GetInputSettings", dados={"inputName": f"Câmera {url}"}))
    agent.use("funcao_obs", pedido="SetInputSettings", dados={"inputName": f"Câmera {url}", "inputSettings": {"input": url}})
    assert "camera.exemplo.test" in outputs[-1]
    with db_session() as session:
        trail = json.dumps([[r.args, r.detail] for r in session.query(AuditLog)], ensure_ascii=False)
    assert "SEGREDO" not in "".join(outputs) + trail


def test_nao_remove_o_que_esta_no_ar_nem_o_que_e_do_sistema(agent):
    agent.sim.add_input("Slide", "image_source", agent.sim.add_scene("ABERTURA"))
    agent.use("cortar_para", cena="ABERTURA")
    assert "no ar" in agent.fails("remover_cena", cena="ABERTURA")
    assert "no ar" in agent.fails("remover_fonte", fonte="Slide")
    for scene in ("CAM FRENTE", "NOTICIA AUTO"):
        assert "usada pelo sistema" in agent.fails("remover_cena", cena=scene)
    # dentro de uma que está dentro da que está no ar, e mesmo escondida: alguém pode mostrar a qualquer hora
    middle, inner = agent.sim.add_scene("QUADRO"), agent.sim.add_scene("VINHETA")
    agent.sim.add_item(agent.sim.scene("ABERTURA"), middle.uuid)
    agent.sim.add_item(middle, inner.uuid, False)
    for scene in ("QUADRO", "VINHETA"):
        assert "no ar" in agent.fails("remover_cena", cena=scene)
    for request, tool in (("RemoveScene", "remover_cena"), ("RemoveInput", "remover_fonte")):
        assert f"use {tool}" in agent.fails("funcao_obs", pedido=request, dados={"sceneName": "VINHETA"})
    assert {"ABERTURA", "QUADRO", "VINHETA"} <= {scene.name for scene in agent.sim.scenes.values()}


def test_patrocinador_com_cena_muda_recebe_o_aviso(agent):
    agent.sim.add_input("Banner", "image_source", agent.sim.add_scene("BANNER"))
    created = agent.use("cadastrar_patrocinador", nome="Padaria Exemplo", tipo_material="cena", cena="BANNER")
    assert "não vai ao ar" in created and "Áudio da mesa" in created
    agent.use("levar_som_para_cena", cena="BANNER")
    assert "ATENÇÃO" not in agent.use("editar_patrocinador", id=1, frase="Pão quente")


def test_historico_filtra(agent):
    with db_session() as session:
        for kind, result in (("noticia", "exibido"), ("patrocinador", "falhou")):
            session.add(DisplayLog(kind=kind, item_title=kind, result=result))
    history = json.loads(agent.use("historico_exibicoes", tipo="noticia"))
    assert [row["item"] for row in history["exibicoes"]] == ["noticia"] and "aviso" not in history
    cut = json.loads(agent.use("historico_exibicoes", limite=1))
    assert len(cut["exibicoes"]) == 1 and cut["total"] == 2 and cut["resumo"] == {"exibido": 1, "falhou": 1}
    assert "só as 1 mais recentes" in cut["aviso"]
