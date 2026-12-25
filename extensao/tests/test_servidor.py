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
    """OBS de mentira: anota os pedidos e devolve respostas combinadas (prontas, ou uma função que recebe o pedido)."""
    sent, replies = [], {}

    async def execute(request, **data):
        sent.append((request, data))
        reply = replies.get(request, {})
        return reply(**data) if callable(reply) else reply

    monkeypatch.setattr(server.client, "execute", execute)
    monkeypatch.setattr(server, "PAGE_READY_S", 0)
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
    replies["GetSceneList"] = {"currentProgramSceneName": "CAM FRENTE"}
    replies["GetSourceScreenshot"] = {"imageData": "data:image/jpg;base64,/9j/4AAQ"}
    result = call("ver_imagem")
    content = result[0] if isinstance(result, tuple) else result
    assert content[0].type == "image" and content[0].mimeType == "image/jpeg"
    assert sent[1][1]["sourceName"] == "CAM FRENTE"
    replies["GetSceneList"] = {"currentProgramSceneName": None}  # a cena do ar foi apagada no modo estúdio
    with pytest.raises(Exception, match="nenhuma cena no ar"):
        call("ver_imagem")


class Obs:
    """OBS de mentira com cenas de verdade: o que é criado, posicionado e ligado fica guardado."""

    SOUND, IMAGE, PAGE = 2, 1, 3  # inputKindCaps: só som, só imagem, os dois

    def __init__(self, replies):
        self.scenes: dict[str, list[dict]] = {}
        self.inputs: dict[str, int] = {}
        self.settings: dict[str, dict] = {}
        self.overrides: dict[str, tuple] = {}
        self.program, self.preview = "CAM 1", "CAM 1"
        self.studio = False
        self.previews: list[str] = []
        self.sound_log: list[set[str]] = []  # o que soava no ar depois de cada coisa ligada ou desligada
        replies.update({name[2:]: getattr(self, name) for name in dir(self) if name.startswith("r_")})

    def scene(self, name, *sources):
        self.scenes[name] = []
        for source in sources:
            self.r_CreateSceneItem(name, source)

    def heard(self, scene=None):
        """O que soa na cena (sem dizer qual, na que está no ar), entrando nas de dentro. Repetido, soaria dobrado."""
        names = []
        for item in self.scenes[scene or self.program]:
            if item["sceneItemEnabled"] and item["sourceName"] in self.scenes:
                names += self.heard(item["sourceName"])
            elif item["sceneItemEnabled"] and self.inputs[item["sourceName"]] == self.SOUND:
                names.append(item["sourceName"])
        return sorted(names)

    def shown(self, scene):
        """Nome -> se está fora da tela, do que está ligado na cena."""
        return {i["sourceName"]: i["sceneItemTransform"]["positionX"] < 0 for i in self.scenes[scene] if i["sceneItemEnabled"]}

    def _item(self, scene, item_id):
        return next(i for i in self.scenes[scene] if i["sceneItemId"] == item_id)

    def r_CreateScene(self, sceneName):
        self.scenes[sceneName] = []

    def r_CreateInput(self, sceneName, inputName, inputKind, inputSettings):
        self.inputs[inputName] = self.PAGE if inputKind == "browser_source" else self.IMAGE
        self.settings[inputName] = inputSettings
        return self.r_CreateSceneItem(sceneName, inputName)

    def r_CreateSceneItem(self, sceneName, sourceName, sceneItemEnabled=True):
        items = self.scenes[sceneName]
        items.append({"sceneItemId": len(items) + 1, "sourceName": sourceName, "sceneItemEnabled": sceneItemEnabled, "isGroup": False,
                      "sourceType": "OBS_SOURCE_TYPE_SCENE" if sourceName in self.scenes else "OBS_SOURCE_TYPE_INPUT",
                      "sceneItemTransform": {"positionX": 0.0, "positionY": 0.0}})
        return {"sceneItemId": len(items)}

    def r_SetSceneItemEnabled(self, sceneName, sceneItemId, sceneItemEnabled):
        self._item(sceneName, sceneItemId)["sceneItemEnabled"] = sceneItemEnabled
        self.sound_log.append(set(self.heard()))

    def r_SetSceneItemTransform(self, sceneName, sceneItemId, sceneItemTransform):
        self._item(sceneName, sceneItemId)["sceneItemTransform"] = dict(sceneItemTransform)

    def r_SetSceneSceneTransitionOverride(self, sceneName, transitionName, transitionDuration):
        self.overrides[sceneName] = (transitionName, transitionDuration)

    def r_GetSceneSceneTransitionOverride(self, sceneName):
        name, duration = self.overrides.get(sceneName, (None, None))
        return {"transitionName": name, "transitionDuration": duration}

    def r_SetCurrentPreviewScene(self, sceneName):
        self.preview = sceneName
        self.previews.append(sceneName)

    r_GetSceneList = lambda self: {"currentProgramSceneName": self.program,  # noqa: E731
                                   "scenes": [{"sceneName": name} for name in self.scenes]}
    r_GetInputList = lambda self: {"inputs": [{"inputName": n, "inputKindCaps": caps, "unversionedInputKind":  # noqa: E731
                                               "browser_source" if caps == self.PAGE else "outra"} for n, caps in self.inputs.items()]}
    r_GetInputSettings = lambda self, inputName: {"inputSettings": self.settings.get(inputName, {})}  # noqa: E731
    r_SetInputSettings = lambda self, inputName, inputSettings, overlay: self.settings[inputName].update(inputSettings)  # noqa: E731
    r_GetSceneItemList = lambda self, sceneName: {"sceneItems": [dict(i) for i in self.scenes[sceneName]]}  # noqa: E731
    r_GetVideoSettings = lambda self: {"baseWidth": 1280, "baseHeight": 720}  # noqa: E731
    r_GetCurrentPreviewScene = lambda self: {"currentPreviewSceneName": self.preview}  # noqa: E731
    r_GetStudioModeEnabled = lambda self: {"studioModeEnabled": self.studio}  # noqa: E731
    r_GetSourceScreenshot = lambda self, sourceName, **_: {"imageData": "data:image/jpg;base64,/9j/4AAQ"}  # noqa: E731


@pytest.fixture
def studio(obs):
    """Duas câmeras: a primeira com o microfone do estúdio, a outra com o da rua."""
    fake = Obs(obs[1])
    fake.inputs |= {"Webcam": Obs.IMAGE, "Webcam 2": Obs.IMAGE, "Microfone": Obs.SOUND, "Rua": Obs.SOUND, "GC": Obs.PAGE}
    fake.scene("CAM 1", "Webcam", "Microfone", "GC")
    fake.scene("CAM 2", "Webcam 2", "Rua")
    return fake


def use(**args):
    return call("usar_layout", **{"cena": "N", "layout": "noticia", "campos": {"titulo": "Olá"}, **args})


def test_usar_layout_cria_a_cena_uma_vez_e_troca_a_camera(obs, studio):
    sent, _ = obs
    use(camera="Webcam")
    window = next(i for i in studio.scenes["N"] if i["sourceName"] == "Webcam")["sceneItemTransform"]
    assert (round(window["positionX"]), round(window["positionY"]), round(window["boundsWidth"])) == (933, 463, 320)  # tela 720p
    created = len(studio.scenes["N"])
    use(campos={"titulo": "Outra"}, camera="Webcam 2")
    assert [r for r, _ in sent].count("CreateScene") == 1 and [r for r, _ in sent].count("CreateInput") == 2
    assert len(studio.scenes["N"]) == created + 1 and "Outra" in dict(sent)["SetInputSettings"]["inputSettings"]["url"]
    assert set(studio.shown("N")) == {"N (fundo)", "N (arte)", "Webcam 2", "Microfone"}


def test_a_cena_da_arte_leva_o_som_do_que_esta_no_ar(studio):
    """Som que está só na cena da câmera se cala quando outra entra: ele vai junto, fora da tela."""
    reply = reply_json(use())
    assert studio.shown("N") == {"N (fundo)": False, "N (arte)": False, "Microfone": True}
    assert "CAM 1" in reply["som"] and "Microfone" in reply["som"]
    studio.program = "CAM 2"
    use()
    assert studio.shown("N") == {"N (fundo)": False, "N (arte)": False, "Rua": True}
    studio.program = "CAM 1"
    use()
    assert studio.shown("N")["Microfone"] and len(studio.scenes["N"]) == 4  # liga de novo o que já estava lá


def test_o_som_nunca_fica_dobrado(studio):
    use(camera="CAM 1")  # a cena da câmera, na janelinha, já traz o microfone
    assert studio.shown("N") == {"N (fundo)": False, "N (arte)": False, "CAM 1": False}
    use(camera="Webcam")
    assert studio.shown("N") == {"N (fundo)": False, "N (arte)": False, "Webcam": False, "Microfone": True}


def test_pagina_so_conta_como_som_quando_o_obs_controla_o_audio_dela(studio):
    studio.settings["GC"] = {"reroute_audio": True}
    use()
    assert studio.shown("N")["GC"] is True


@pytest.mark.parametrize("before", ["CAM 1", "CAM 2"])
@pytest.mark.parametrize("after", ["Webcam", "Webcam 2", "CAM 1", "CAM 2"])
def test_trocar_a_camera_com_a_arte_no_ar_nao_cala_ninguem(studio, before, after):
    """O microfone vem dentro da cena da câmera que está na janela: tirá-la dali não pode calá-lo."""
    use(camera=before)
    studio.program = "N"
    sounding = studio.heard()
    assert "Microfone" in sounding
    studio.sound_log.clear()
    use(camera=after)
    assert set(studio.heard()) >= set(sounding) and len(studio.heard()) == len(set(studio.heard()))
    assert all(now >= set(sounding) for now in studio.sound_log)


def test_cena_do_operador_nunca_e_coberta(studio):
    """'Põe a notícia na CAM 1': o fundo e a arte tapariam a câmera, ao vivo."""
    before = [dict(item) for item in studio.scenes["CAM 1"]]
    with pytest.raises(Exception, match="escolha outro nome"):
        use(cena="CAM 1")
    assert studio.scenes["CAM 1"] == before
    studio.scene("N")  # vazia, ou que ficou pela metade: só tem coisas nossas
    use()
    assert "N (arte)" in studio.shown("N")
    studio.scenes["Notícia"] = studio.scenes.pop("N")  # renomeada no OBS: continua sendo a mesma arte
    use(cena="Notícia", campos={"titulo": "Outra"})
    assert "Outra" in studio.settings["N (arte)"]["url"] and "Notícia (arte)" not in studio.inputs


def test_camera_que_nao_existe_e_recusada_antes_de_criar_a_cena(studio):
    with pytest.raises(Exception, match="CAM 9"):
        use(camera="CAM 9")
    assert "N" not in studio.scenes


def test_com_a_arte_no_ar_o_som_dela_fica_como_esta(studio):
    use()
    studio.program = "N"
    before = studio.shown("N")
    content = use(campos={"titulo": "Outra"})
    assert studio.shown("N") == before
    assert [c.type for c in content] == ["text", "image"]  # já dá para ver como ficou


def test_mostra_a_arte_e_devolve_o_preview_do_operador(studio):
    studio.studio, studio.preview = True, "CAM 2"
    content = use()
    assert [c.type for c in content] == ["text", "image"]
    assert studio.previews == ["N", "CAM 2"]


def test_nao_desfaz_o_que_o_operador_pos_no_preview_enquanto_isso(obs, studio):
    studio.studio = True

    def operator_moves(sourceName, **_):
        studio.preview = "CAM 2"
        return {"imageData": "data:image/jpg;base64,/9j/4AAQ"}

    obs[1]["GetSourceScreenshot"] = operator_moves
    use()
    assert studio.preview == "CAM 2" and studio.previews == ["N"]


def test_sem_modo_estudio_explica_como_ver_antes(studio):
    content = use()
    assert [c.type for c in content] == ["text"] and "modo estúdio" in content[0].text
    assert studio.previews == []


@pytest.mark.parametrize(("override", "after"), [(("Esmaecer", 500), (None, None)), (("Stinger", 1200), ("Stinger", 1200))])
def test_tira_a_transicao_propria_que_a_versao_antiga_punha(studio, override, after):
    """A 0.1.0 punha uma transição só da cena. No OBS, cortar no meio dela congela a imagem que vai ao ar."""
    use()
    assert "N" not in studio.overrides
    studio.overrides["N"] = override
    use()
    assert studio.overrides["N"] == after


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
