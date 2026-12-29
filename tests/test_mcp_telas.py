"""Telas e programas pelo MCP, como uma pessoa pede pelo chat: o que faz direto, o que pergunta antes e o que volta."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from app import settings_store
from app.db.models import AuditLog
from app.db.session import db_session
from app.mcp.registry import TOOLS
from app.mcp.server import INSTRUCTIONS
from app.programs import service as programs
from app.screens import service as screens
from app.settings_store import KEY_AUTOMATION
from app.sponsors import service as sponsors
from app.timeutil import now_local
from tests.conftest import eventually, make_token, make_user
from tests.test_mcp import PENDING, agent, call, rpc, text_of, tools_for  # noqa: F401 (agent é a fixture)
from tests.test_telas import picture_art

SCREEN = ('<!DOCTYPE html><html><head><meta name="janela" content="30,170,1020,476"><style>h1{color:gold}</style></head>'
          '<body><h1 data-vivo="textos.titulo">Título</h1><p id="hora" data-relogio="HH:mm"></p></body></html>')


def data_of(result: dict) -> dict:
    return result["structuredContent"]


@pytest.fixture
def ask(agent):  # noqa: F811
    """Chama sem confirmar e devolve a resposta inteira."""
    return lambda name, **arguments: call(agent, agent.token, name, arguments)


# --------------------------------------------------------------- cada ferramenta
def test_todas_as_de_telas_e_programas_funcionam(agent, pages):  # noqa: F811
    """Tudo montado pelo chat, da cena vazia ao programa no ar. No fim, nenhuma ferramenta ficou de fora."""
    sim, used, original = agent.sim, set(), agent.use

    def use(name: str, **arguments) -> str:
        used.add(name)
        return original(name, **arguments)

    # uma cena montada peça por peça
    sim.add_input("NDI estúdio", "ndi_source", sim.scene("CAM LADO"), ndi_source_name="PC (SAIDA)")
    assert "fora do ar" in use("obs_live_criar_cena", nome="AO VIVO – PRINCIPAL")
    assert "já existe" in use("obs_live_criar_cena", nome="ao vivo – principal")
    assert "Versão" not in use("obs_live_criar_fonte_navegador", cena="AO VIVO – PRINCIPAL", nome="Visual (tela)", html=SCREEN)
    use("obs_live_adicionar_fonte_existente", cena="AO VIVO – PRINCIPAL", fonte="NDI estúdio", posicao_x=30, posicao_y=170,
        largura=1020, altura=476, ajuste="preencher", ordem_camada=0)
    scene = sim.scene("AO VIVO – PRINCIPAL")
    visible = [sim.inputs[i.source].name for i in scene.items if i.transform["positionX"] > -10000]
    assert visible == ["NDI estúdio", "Visual (tela)"]
    use("ajustar_fonte_na_cena", cena="AO VIVO – PRINCIPAL", fonte="NDI", corte_topo=10)
    sim.devices["monitor_capture"] = [("Monitor 1", "mon1")]
    assert "Monitor 1" in use("listar_aparelhos", tipo="tela_do_pc")
    use("obs_live_criar_cena", nome="Tela do PC")
    use("por_aparelho_na_cena", cena="Tela do PC", nome="Monitor", tipo="tela_do_pc", aparelho="monitor 1")
    assert sim.input("Monitor").settings == {"monitor_id": "mon1", "capture_cursor": False}
    art = picture_art("Selo")
    use("por_arte_na_cena", cena="AO VIVO – PRINCIPAL", arte_id=art, posicao_x=1700, posicao_y=20, largura=200)
    use("duplicar_cena", cena="AO VIVO – PRINCIPAL", nome="Ensaio")
    use("tirar_fonte_da_cena", cena="Ensaio", fonte="Selo")
    use("renomear", de="Ensaio", para="Rascunho")
    use("filtro_na_fonte", fonte="NDI estúdio", acao="por", tipo="cor", ajustes={"contrast": 0.2})
    assert sim.input("NDI estúdio").filters[0]["filterSettings"] == {"contrast": 0.2}
    for action in ("desligar", "ligar", "tirar"):
        use("filtro_na_fonte", fonte="NDI estúdio", acao=action, tipo="cor")
    assert json.loads(use("filtro_na_fonte", fonte="NDI estúdio", acao="ver"))["filtros"] == []

    # telas
    guide = use("guia_das_telas")
    assert "data-vivo" in guide and '"modelos"' in guide and '"grade"' in guide
    listed = json.loads(use("listar_telas"))["telas"]
    assert [(t["nome"], t["cenas"], t["no_ar"]) for t in listed] == [("Visual (tela)", ["AO VIVO – PRINCIPAL", "Rascunho"], False)]
    assert "Versão 2" in use("editar_tela", tela="Visual", trocas=[{"de": "gold", "para": "white"}], textos={"titulo": "Oi"})
    assert screens.find("Visual").texts == {"titulo": "Oi"} and "color:white" in use("ver_tela", tela="Visual")
    use("restaurar_tela", tela="Visual")
    assert "color:gold" in use("ver_tela", tela="Visual")
    use("criar_tela_do_modelo", modelo="Visual (tela)", cena="VITRINE", textos={"titulo": "Vitrine"})
    assert screens.find("VITRINE (tela)").texts == {"titulo": "Vitrine"}
    use("liberar_site_nas_telas", site="https://example.com/x")
    assert settings_store.screens().sites == ["https://example.com"]
    use("liberar_site_nas_telas", site="example.com", liberar=False)
    assert "por cima de 'CAM FRENTE'" in use("mostrar_animacao", html="<p>Parabéns</p>", segundos=60)
    assert "Animação por cima" in sim.shown_names()
    use("mostrar_animacao", parar=True)
    assert "Animação por cima" not in sim.shown_names()

    # programas, com horário e tela
    now = now_local()
    later = {"dias": ["todos"], "inicio": f"{now + timedelta(hours=2):%H:%M}", "fim": f"{now + timedelta(hours=3):%H:%M}"}
    use("salvar_programa", nome="Ao vivo", padrao=True, cena="AO VIVO – PRINCIPAL")
    created = json.loads(use("salvar_programa", nome="Feira", apresentador="Ana", horarios=[later], cena="VITRINE", edicao=87))
    assert any("não entra sozinha" in note for note in created["avisos"]) and any("de 'Feira'" in n for n in created["avisos"])
    assert screens.find("VITRINE (tela)").program_id == created["programa"]["id"]
    assert json.loads(use("listar_programas"))["agora"]["nome"] == "Ao vivo"
    assert json.loads(use("configurar_programas", troca_automatica=True, duracao_ms=100))["configuracao"]["troca_automatica"]
    assert "No ar: VITRINE" in use("iniciar_programa", programa="feira", ate=later["fim"])
    agent.portal.call(eventually, lambda: sim.on_screen == "VITRINE")
    assert json.loads(use("estado_geral"))["programa_da_radio"]["nome"] == "Feira"
    assert "Agora vale 'Ao vivo'" in use("encerrar_programa")
    agent.portal.call(eventually, lambda: sim.on_screen == "AO VIVO – PRINCIPAL")

    # listas, dados da rádio, música e tempo
    use("salvar_itens", lista="entidades", programa="Feira", itens=[{"titulo": "Entidade A", "contato": "(66) 3000-0000"}])
    use("salvar_itens", lista="produtos", programa="Feira", itens=[
        {"titulo": "Bolsa", "grupo": "Entidade A", "preco": "R$ 25,00", "imagem": art, "destaque": True},
        {"titulo": "Vela", "grupo": "Entidade A"}])
    found = json.loads(use("listar_itens", programa="Feira", lista="produtos"))["itens"]
    assert [item["titulo"] for item in found] == ["Bolsa", "Vela"]
    use("remover_itens", ids=[found[1]["id"]])
    use("configurar_radio", nome="Rádio Exemplo", logo=art, avisos=["Fique com a gente"], patrocinador_troca_s=6)
    assert settings_store.radio().logo == art and settings_store.screens().patrocinador_troca_s == 6
    assert "Tocando agora: Banda - Canção" in use("informar_musica", titulo="Canção", artista="Banda")
    linked = json.loads(use("configurar_musica", origem="envio"))
    assert "/musica/" in linked["link_de_envio"] and linked["tocando_agora"] is None
    assert "contato" in json.loads(use("configurar_tempo", ligado=True, latitude=-10.1, longitude=-50.5))["falta"]

    # limpeza
    assert "está no ar" in agent.fails("remover_tela", tela="Visual")
    use("remover_tela", tela="VITRINE (tela)")
    use("remover_programa", programa="Feira")
    assert {screen.name for screen in screens.list_screens()} == {"Visual (tela)", "Animação por cima"}
    assert not sim.streaming and not sim.recording

    ours = {tool.name for tool in TOOLS.values() if tool.handler.__module__.endswith((".telas", ".programas"))}
    assert ours <= used
    with db_session() as session:  # tudo o que foi pedido está na auditoria
        assert {row.action for row in session.query(AuditLog).filter_by(source="mcp")} >= ours


# ------------------------------------------------- quem usa não vê o código
def test_programa_novo_com_os_dados_que_ele_precisar(agent, ask, pages):  # noqa: F811
    """Dentro de `campos` ou solto no item, que é como um agente escreve quando não lê o esquema: vale dos dois jeitos."""
    agent.use("salvar_programa", nome="Bichos")
    made = json.loads(agent.use("salvar_itens", lista="animais", programa="Bichos", itens=[
        {"titulo": "Rex", "campos": {"idade": "2 anos"}, "porte": "médio"}, {"titulo": "Mia", "raça": "SRD"}]))["itens"]
    assert [item["campos"] for item in made] == [{"porte": "médio", "idade": "2 anos"}, {"raca": "SRD"}]
    assert "Arte 99 não existe" in agent.fails("salvar_itens", lista="animais", itens=[{"titulo": "Bob", "campos": {"foto2": "arte:99"}}])


def test_avisa_do_campo_que_a_ferramenta_nao_tem(agent, ask):  # noqa: F811
    """O pydantic joga fora calado, e o agente diria ao usuário que fez."""
    hours = {"dias": ["todos"], "inicio": "10:00", "fim": "11:00", "fuso": "local"}
    result = ask("salvar_programa", nome="Bichos", cor="verde", horarios=[hours])
    assert "não valeram: cor, horarios.fuso." in text_of(result) and json.loads(result["content"][0]["text"])["programa"]["nome"] == "Bichos"
    pending = text_of(ask("iniciar_programa", programa="Bichos", hora="10:00"))
    assert PENDING in pending and "não valeram: hora." in pending
    assert "não valeram" not in text_of(ask("estado_geral"))


def test_o_defeito_da_pagina_volta_na_resposta(agent, ask, pages, monkeypatch):  # noqa: F811
    monkeypatch.setattr("app.mcp.tools.telas.MIDDLE_S", 0)
    ask("obs_live_criar_cena", nome="Rascunho")
    ask("obs_live_criar_fonte_navegador", cena="Rascunho", nome="Tela", html=SCREEN)
    screen, watcher = screens.find("Tela"), agent.services.screens
    for text in ("x is not defined (linha 3)", "bloqueado pela segurança (img-src): https://fotos.exemplo.com/a.png"):
        watcher.complained(screen, text, version="2")
    result = ask("editar_tela", tela="Tela", trocas=[{"de": "</body>", "para": '<img src="https://fotos.exemplo.com/a.png"></body>'}])
    assert "defeitos nesta página: x is not defined (linha 3)." in text_of(result)  # do endereço, a resposta já falou
    shown = call(agent, agent.token, "mostrar_animacao", {"html": "<p>Oi</p>", "segundos": 60, "confirmado": False})
    assert PENDING in text_of(shown)
    shown = call(agent, agent.token, "mostrar_animacao", {"segundos": 60, "confirmado": True})
    assert [part["type"] for part in shown["content"]] == ["text", "image"]
    agent.use("mostrar_animacao", parar=True)


# ---------------------------------------------------------- perguntar antes
def test_rascunho_fora_do_ar_nao_pergunta(agent, ask, pages):  # noqa: F811
    for name, arguments in (("obs_live_criar_cena", {"nome": "Rascunho"}),
                            ("obs_live_criar_fonte_navegador", {"cena": "Rascunho", "nome": "Tela", "html": SCREEN}),
                            ("obs_live_adicionar_fonte_existente", {"cena": "Rascunho", "fonte": "Webcam da frente"}),
                            ("editar_tela", {"tela": "Tela", "trocas": [{"de": "gold", "para": "red"}]})):
        result = ask(name, **arguments)
        assert PENDING not in text_of(result) and not result.get("isError"), (name, text_of(result))


def test_no_ar_pergunta_e_o_html_nao_precisa_vir_de_novo(agent, ask, pages):  # noqa: F811
    """O agente não reescreve milhares de letras na hora do sim: vale o HTML que veio com a pergunta."""
    first = ask("obs_live_criar_fonte_navegador", cena="CAM FRENTE", nome="Selo", html=SCREEN)
    assert PENDING in text_of(first) and "NO AR" in text_of(first) and "mas sem html" in text_of(first)
    assert screens.list_screens() == [] and "Selo" not in {i.name for i in agent.sim.inputs.values()}
    done = ask("obs_live_criar_fonte_navegador", cena="CAM FRENTE", nome="Selo", confirmado=True)
    assert "criada" in text_of(done) and screens.html_of(screens.find("Selo")) == SCREEN
    again = ask("obs_live_criar_fonte_navegador", cena="CAM FRENTE", nome="Selo", html=SCREEN)  # o agente repetiu o pedido
    assert PENDING not in text_of(again) and screens.find("Selo").version == 1
    changed = ask("editar_tela", tela="Selo", trocas=[{"de": "gold", "para": "red"}])
    assert "NO AR" in text_of(changed) and screens.find("Selo").version == 1
    ask("editar_tela", tela="Selo", confirmado=True)
    assert "color:red" in screens.html_of(screens.find("Selo"))
    assert "Mande o HTML" in text_of(ask("obs_live_criar_fonte_navegador", cena="CAM FRENTE", nome="Selo", confirmado=True))


def test_sim_sem_pergunta_nao_vale(agent, ask):  # noqa: F811
    """Dizer `confirmado=true` de primeira não adianta: só vale depois da pergunta."""
    for name, arguments in (("obs_live_adicionar_fonte_existente", {"cena": "CAM FRENTE", "fonte": "Webcam do lado"}),
                            ("mostrar_animacao", {"html": "<p>oi</p>"}), ("liberar_site_nas_telas", {"site": "example.com"}),
                            ("filtro_na_fonte", {"fonte": "Webcam da frente", "acao": "por", "tipo": "cor"}),
                            ("renomear", {"de": "CAM LADO", "para": "Outra"})):
        before = len(agent.sim.requests)
        assert PENDING in text_of(ask(name, **arguments, confirmado=True)), name
        assert not [r for r, _d in agent.sim.requests[before:] if not r.startswith("Get")], name


def test_erro_aparece_antes_da_pergunta(agent, ask):  # noqa: F811
    programs.save(None, {"name": "Feira", "scene_name": "Não existe"})
    for name, arguments, problem in (
            ("obs_live_criar_fonte_navegador", {"cena": "CAM FRENTE", "nome": "T", "html": "<img src='arte:9'>"}, "arte:9"),
            ("obs_live_criar_fonte_navegador", {"cena": "CAM FRENTE", "nome": "T"}, "um dos dois"),
            ("obs_live_criar_fonte_navegador", {"cena": "Nenhuma", "nome": "T", "html": SCREEN}, "Nenhuma"),
            ("iniciar_programa", {"programa": "Feira"}, "não está no OBS"),
            ("iniciar_programa", {"programa": "Feira", "ate": "25h"}, "Hora inválida"),
            ("editar_tela", {"tela": "x", "html": SCREEN}, "x"),
            ("liberar_site_nas_telas", {"site": "http://192.168.0.1"}, "não serve"),
            ("encerrar_programa", {}, "Nenhum programa"),
            ("obs_live_criar_fonte_navegador", {"cena": "CAM FRENTE", "nome": "T", "url": "http://10.0.0.1/x"}, "https"),
            ("obs_live_adicionar_fonte_existente", {"cena": "CAM FRENTE", "fonte": "Outra câmera"}, "Outra câmera"),
            ("ajustar_fonte_na_cena", {"cena": "CAM FRENTE", "fonte": "Webcam do lado", "posicao_x": 1}, "Webcam do lado"),
            ("tirar_fonte_da_cena", {"cena": "CAM FRENTE", "fonte": "Webcam do lado"}, "Webcam do lado"),
            ("por_arte_na_cena", {"cena": "CAM FRENTE", "arte_id": 9}, "9"),
            ("filtro_na_fonte", {"fonte": "Webcam da frente", "acao": "por"}, "Diga o tipo"),
            ("filtro_na_fonte", {"fonte": "Webcam da frente", "acao": "por", "tipo": "cor", "ajustes": {"brilho": 1}}, "brilho"),
            ("filtro_na_fonte", {"fonte": "Webcam da frente", "acao": "tirar", "tipo": "cor"}, "não tem esse filtro")):
        result = ask(name, **arguments)
        assert result["isError"] and problem in text_of(result), (name, text_of(result))


def test_a_pergunta_diz_o_nome_certo(agent, ask, pages):  # noqa: F811
    """Quem responde "sim" precisa saber a quê: o nome inteiro, e não o pedaço que o agente mandou."""
    art = picture_art("Selo de Natal")
    for name, arguments, words in (
            ("obs_live_adicionar_fonte_existente", {"cena": "frente", "fonte": "do lado"}, "'Webcam do lado' na cena 'CAM FRENTE'"),
            ("ajustar_fonte_na_cena", {"cena": "frente", "fonte": "webcam", "girar": 5}, "'Webcam da frente' na cena 'CAM FRENTE'"),
            ("por_arte_na_cena", {"cena": "frente", "arte_id": art}, "'Selo de Natal'")):
        assert words in text_of(ask(name, **arguments)), name
    ask("obs_live_criar_cena", nome="A")
    ask("obs_live_criar_fonte_navegador", cena="A", nome="Tela", html=SCREEN)
    ask("editar_tela", tela="Tela", trocas=[{"de": "gold", "para": "red"}])
    programs.save(None, {"name": "Feira", "scene_name": "A"})
    assert "à versão 1" in text_of(ask("restaurar_tela", tela="Tela"))
    assert "não está guardada" in text_of(ask("restaurar_tela", tela="Tela", versao=7))


@pytest.mark.parametrize(("now", "text", "expected"), [
    ("08:00", "22:00", "29 22:00"), ("23:30", "00:30", "30 00:30"), ("10:00", "09:00", None), ("10:00", "", "")])
def test_ate_que_horas(monkeypatch, now, text, expected):
    """`até 22h` pedido de manhã é hoje; uma hora que já passou é engano, a não ser de madrugada."""
    from datetime import datetime

    from app.mcp.tools import programas
    from app.programs.service import ProgramError
    from app.timeutil import local_tz

    clock = datetime.strptime(f"2026-12-29 {now}", "%Y-%m-%d %H:%M").replace(tzinfo=local_tz())
    monkeypatch.setattr(programas, "now_local", lambda: clock)
    if expected is None:
        with pytest.raises(ProgramError, match="já passou"):
            programas._until(text)
    else:
        until = programas._until(text)
        assert (f"{until:%d %H:%M}" if until else "") == expected


def test_falha_no_obs_volta_como_erro_e_nao_deixa_restos(agent, ask):  # noqa: F811
    agent.sim.fail["SetSceneItemTransform"] = 703
    result = ask("criar_tela_do_modelo", modelo="nenhum", cena="Nova")
    assert result["isError"] and "Modelos:" in text_of(result)
    ask("obs_live_criar_cena", nome="Nova")
    assert ask("obs_live_criar_fonte_navegador", cena="Nova", nome="Tela", html=SCREEN)["isError"]
    assert screens.list_screens() == [] and "Tela" not in {i.name for i in agent.sim.inputs.values()}


def test_nada_disso_mexe_na_transmissao_nem_no_modo_automatico(agent, ask, pages):  # noqa: F811
    agent.sim.requests.clear()
    before = settings_store.get_raw(KEY_AUTOMATION), agent.services.engine.mode, agent.sim.program
    ask("obs_live_criar_cena", nome="A")
    ask("obs_live_criar_fonte_navegador", cena="A", nome="T", html=SCREEN)
    ask("obs_live_adicionar_fonte_existente", cena="A", fonte="Webcam da frente", ordem_camada=0)
    ask("criar_tela_do_modelo", modelo="T", cena="B")
    assert (settings_store.get_raw(KEY_AUTOMATION), agent.services.engine.mode, agent.sim.program) == before
    forbidden = ("Stream", "Record", "CurrentProgramScene", "StudioMode", "SceneTransition", "RemoveInput", "RemoveScene")
    assert not [name for name, _d in agent.sim.requests if not name.startswith("Get") and any(word in name for word in forbidden)]


# ------------------------------------------------------------- respostas e regras
def test_a_resposta_traz_dados_e_foto(agent, ask, pages):  # noqa: F811
    ask("obs_live_criar_cena", nome="A")
    result = ask("obs_live_criar_fonte_navegador", cena="A", nome="T", html=SCREEN, posicao_x=10, largura=800, altura=600)
    data = data_of(result)
    assert data["situacao"] == "criada" and data["cena"]["nome"] == "A" and data["cena"]["id"]
    assert (data["fonte"]["nome"], data["fonte"]["x"], data["fonte"]["largura"], data["fonte"]["altura"]) == ("T", 10, 800, 600)
    assert data["tela"]["versao"] == 1 and data["avisos"] == []
    assert any(part["type"] == "image" for part in result["content"])


def test_esquemas_que_qualquer_aplicativo_entende(app_client):
    tools = tools_for(app_client, make_token(make_user("diretora", "superadmin")))
    text = json.dumps(list(tools.values()), ensure_ascii=False)
    assert "$ref" not in text and "$defs" not in text
    attachments = tools["receber_arquivos"]
    assert attachments["_meta"] == {"openai/fileParams": ["arquivos"]}
    assert set(attachments["inputSchema"]["properties"]["arquivos"]["items"]["properties"]) == {
        "download_url", "file_id", "mime_type", "file_name"}
    assert tools["guia_das_telas"]["annotations"]["readOnlyHint"] is True
    assert tools["mostrar_animacao"]["annotations"]["destructiveHint"] is True
    assert {"obs_live_criar_cena", "obs_live_criar_fonte_navegador", "obs_live_adicionar_fonte_existente"} <= set(tools)


def test_o_comeco_das_instrucoes_basta(app_client):
    """O ChatGPT pode ler só as primeiras 512 letras."""
    start = INSTRUCTIONS[:512]
    for needed in ("Responda em português", "confirmado=true", "SIM", "não faça testes", "botao_panico"):
        assert needed in start
    # cada ferramenta citada nas instruções e no guia existe mesmo
    import re

    from app.screens.guide import GUIDE

    for name in re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", INSTRUCTIONS + re.sub(r'"[^"]*"', "", GUIDE)):
        if name.split("_")[0] in {"criar", "editar", "listar", "salvar", "remover", "liberar", "mostrar", "restaurar", "configurar",
                                  "informar", "iniciar", "encerrar", "pedir", "receber", "usar", "ver", "capturar", "obs", "guia"}:
            assert name in TOOLS, name


@pytest.mark.parametrize(("role", "permissions", "allowed"), [
    ("admin", None, {"funcao_obs", "guia_das_telas", "salvar_programa", "liberar_site_nas_telas"}),
    ("operador", ["ver_estado", "telas"], {"guia_das_telas"}), ("operador", ["ver_estado", "programas"], {"salvar_programa"})])
def test_quem_pode(app_client, role, permissions, allowed):
    tools = tools_for(app_client, make_token(make_user("alguem", role, permissions)))
    assert set(tools) & {"funcao_obs", "guia_das_telas", "salvar_programa", "liberar_site_nas_telas"} == allowed


def test_arquivo_e_rede_interna_da_musica_so_o_superadmin(app_client):
    token = make_token(make_user("gerente", "admin"))
    for arguments in ({"origem": "arquivo", "arquivo": "C:/x.txt"}, {"origem": "endereco", "endereco": "http://10.0.0.2/s",
                                                                     "rede_local": True}):
        result = call(app_client, token, "configurar_musica", arguments)
        assert result["isError"] and "superadmin" in text_of(result)
    assert settings_store.song().origem == "desligada"


def test_patrocinador_por_programa_pelo_chat(agent):  # noqa: F811
    agent.use("salvar_programa", nome="Feira")
    created = json.loads(agent.use("cadastrar_patrocinador", nome="Mercado Exemplo", tipo_material="card", nivel="master",
                                   programas=["feira"], a_cada_min=15, no_card=False))["patrocinador"]
    sponsor = sponsors.get_sponsor(created["id"])
    assert (sponsor.level, sponsor.on_card, sponsor.on_full, sponsor.gap_min) == ("master", False, True, 15)
    assert sponsor.program_ids == [programs.find("Feira").id] and created["programas"] == ["Feira"]
    agent.use("editar_patrocinador", id=sponsor.id, frase="Preço baixo")
    assert sponsors.get_sponsor(sponsor.id).gap_min == 15  # o que não foi dito fica como está
    agent.use("editar_patrocinador", id=sponsor.id, programas=[], a_cada_min=0, no_card=True, tela_cheia=False)
    sponsor = sponsors.get_sponsor(sponsor.id)
    assert (sponsor.program_ids, sponsor.gap_min, sponsor.on_full) == ([], None, False)
    assert "Não existe o programa" in agent.fails("editar_patrocinador", id=sponsor.id, programas=["Outro"])
    assert "Só neste programa" not in agent.use("remover_programa", programa="Feira")


def test_html_grande_passa_pelo_tunel(agent, ask, pages):  # noqa: F811
    ask("obs_live_criar_cena", nome="A")
    big = SCREEN.replace("</body>", "<p>" + "ção " * 150_000 + "</p></body>")
    assert "criada" in text_of(ask("obs_live_criar_fonte_navegador", cena="A", nome="T", html=big))
    page = text_of(ask("ver_tela", tela="T"))
    assert "chame de novo com a_partir_de=60000" in page and len(page) < 70_000
    assert rpc(agent, agent.token, "tools/list").status_code == 200
