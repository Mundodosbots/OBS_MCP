"""O servidor montado: o que aparece para o agente e o que chega ao OBS."""

import asyncio
import json

import pytest
from obs_mcp.main import mcp as original

from obs_controller import server
from obs_controller.policy import BASE_TOOL_COUNT, CONFIRM, HIDDEN


@pytest.fixture(scope="module")
def tools():
    return {t.name: t for t in asyncio.run(server.mcp.list_tools())}


@pytest.fixture
def obs(monkeypatch):
    """OBS de mentira: anota os pedidos e devolve respostas combinadas."""
    sent, replies = [], {}

    async def execute(request, **data):
        sent.append((request, data))
        return replies.get(request, {})

    monkeypatch.setattr(server.client, "execute", execute)
    return sent, replies


def call(name, /, **args):
    return asyncio.run(server.mcp.call_tool(name, args))


def reply_json(result):
    content = result[0] if isinstance(result, tuple) else result
    return json.loads(content[0].text)


def test_politica_cobre_exatamente_a_versao_revisada(tools):
    base = {t.name for t in asyncio.run(original.list_tools())}
    assert len(base) == BASE_TOOL_COUNT, "o obs-mcp mudou: revise obs_controller/policy.py antes de seguir"
    assert HIDDEN <= base and set(CONFIRM) <= base and not HIDDEN & set(CONFIRM)
    assert set(tools) == base - HIDDEN | {"ver_imagem", "usar_layout"}


def test_so_as_perigosas_pedem_confirmacao(tools):
    assert {n for n, t in tools.items() if "confirmado" in t.inputSchema["properties"]} == set(CONFIRM)
    assert tools["get_scene_list"].annotations.readOnlyHint
    assert tools["stop_stream"].annotations.destructiveHint and not tools["stop_stream"].annotations.readOnlyHint


@pytest.mark.parametrize("name", sorted(CONFIRM))
def test_perigosa_so_chega_ao_obs_depois_do_sim(name, tools, obs):
    sent, _ = obs
    schema = tools[name].inputSchema
    kinds = {"string": "X", "integer": 1, "number": 1, "boolean": True}
    args = {k: kinds[schema["properties"][k]["type"]] for k in schema.get("required", [])}
    asked = reply_json(call(name, **args))
    assert asked["precisa_confirmar"] and asked["pergunta"].startswith("Confirma ") and "{" not in asked["pergunta"]
    assert sent == []
    call(name, **args, confirmado=True)
    assert len(sent) == 1


def test_senha_da_camera_nao_aparece_nem_e_apagada(obs):
    sent, replies = obs
    replies["GetInputSettings"] = {"inputSettings": {"input": "rtsp://admin:segredo@10.0.0.5/1"}}
    assert "segredo" not in str(call("get_input_settings", input_name="CAM"))
    sent.clear()
    with pytest.raises(Exception, match="senha atual fica como está"):
        call("set_input_settings", input_name="CAM", input_settings={"input": "rtsp://***@10.0.0.5/1"})
    assert sent == []


def test_ver_imagem_devolve_imagem_do_que_esta_no_ar(obs):
    sent, replies = obs
    replies["GetCurrentProgramScene"] = {"currentProgramSceneName": "CAM FRENTE"}
    replies["GetSourceScreenshot"] = {"imageData": "data:image/jpg;base64,/9j/4AAQ"}
    result = call("ver_imagem")
    content = result[0] if isinstance(result, tuple) else result
    assert content[0].type == "image" and content[0].mimeType == "image/jpeg"
    assert sent[1][1]["sourceName"] == "CAM FRENTE"


ITEM = {"sceneItemTransform": {"positionX": 0.0, "positionY": 0.0}}


def test_usar_layout_cria_a_cena_uma_vez_e_troca_a_camera(obs):
    sent, replies = obs
    replies.update({
        "GetSceneList": {"scenes": [{"sceneName": "CAM 1"}]}, "GetInputList": {"inputs": []},
        "GetSceneTransitionList": {"transitions": [{"transitionKind": "cut_transition", "transitionName": "Cortar"},
                                                   {"transitionKind": "fade_transition", "transitionName": "Esmaecer"}]},
        "GetVideoSettings": {"baseWidth": 1280, "baseHeight": 720}, "CreateSceneItem": {"sceneItemId": 3},
        "GetSceneItemList": {"sceneItems": [{"sourceName": "N (fundo)", "sceneItemId": 1, **ITEM}, {"sourceName": "N (arte)", "sceneItemId": 2, **ITEM}]},
    })
    call("usar_layout", cena="N", layout="noticia", campos={"titulo": "Olá"}, camera="CAM 1")
    names = [r for r, _ in sent]
    assert names.count("CreateScene") == 1 and names.count("CreateInput") == 2
    assert dict(sent)["SetSceneSceneTransitionOverride"]["transitionName"] == "Esmaecer"
    window = [d["sceneItemTransform"] for r, d in sent if r == "SetSceneItemTransform"][-1]
    assert (round(window["positionX"]), round(window["positionY"]), round(window["boundsWidth"])) == (933, 463, 320)  # tela 720p

    sent.clear()
    replies["GetSceneList"] = {"scenes": [{"sceneName": "N"}, {"sceneName": "CAM 1"}, {"sceneName": "CAM 2"}]}
    replies["GetInputList"] = {"inputs": [{"inputName": "N (fundo)"}, {"inputName": "N (arte)"}]}
    replies["CreateSceneItem"] = {"sceneItemId": 4}
    replies["GetSceneItemList"]["sceneItems"].append({"sourceName": "CAM 1", "sceneItemId": 3, "sceneItemTransform": window})
    call("usar_layout", cena="N", layout="noticia", campos={"titulo": "Outra"}, camera="CAM 2")
    names = [r for r, _ in sent]
    assert "CreateScene" not in names and "CreateInput" not in names and "SetSceneSceneTransitionOverride" not in names
    shown = {d["sceneItemId"]: d["sceneItemEnabled"] for r, d in sent if r == "SetSceneItemEnabled"}
    assert shown == {1: True, 2: True, 3: False, 4: True}


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({"layout": "nada", "campos": {}}, "Não existe o layout nada"),
        ({"layout": "noticia", "campos": {"preco": "1"}}, "não tem o campo preco"),
        ({"layout": "noticia", "campos": {"imagem": "Z:/nao/existe.jpg"}}, "Não achei a imagem"),
        ({"layout": "patrocinio_card", "campos": {}, "camera": "CAM"}, "não tem janela de câmera"),
        ({"layout": "noticia", "campos": {}, "camera": "N"}, "não podem ser a mesma"),
    ],
)
def test_usar_layout_errado_nao_mexe_no_obs(args, error, obs):
    with pytest.raises(Exception, match=error):
        call("usar_layout", cena="N", **args)
    assert obs[0] == []
