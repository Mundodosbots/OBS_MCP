"""Conexão com o OBS: senha, quedas, volta, OBS ainda abrindo e detecção de mexida manual."""

from __future__ import annotations

import asyncio

import pytest

from app import settings_store
from app.obs.client import ObsAuthError, ObsClient, ObsError, ObsOffline, ObsRequestError
from app.obs.service import ObsService
from tests.conftest import SENHA_OBS, eventually


async def _open(port: int, password: str) -> ObsClient:
    return await ObsClient.open("127.0.0.1", port, password, timeout_s=5, on_event=lambda *_: None)


async def test_senha_certa_errada_e_vazia(simulator):
    client = await _open(simulator.port, SENHA_OBS)
    assert (await client.request("GetVersion", {})).get()["obsVersion"] == "32.2.2"
    await client.close()
    with pytest.raises(ObsAuthError, match="senha do OBS não confere"):
        await _open(simulator.port, "outra")
    with pytest.raises(ObsAuthError, match="pede senha"):
        await _open(simulator.port, "")


async def test_obs_sem_senha(simulator):
    simulator.sim.password = ""
    client = await _open(simulator.port, "")
    assert client.is_open
    await client.close()


async def test_porta_fechada_e_porta_de_outro_programa(simulator):
    port = simulator.port
    simulator.close()
    with pytest.raises(ObsOffline, match="fechado, em modo de segurança ou com o servidor WebSocket desligado"):
        await _open(port, SENHA_OBS)

    async def not_obs(_reader, writer):  # noqa: ANN001
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\noi")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(not_obs, "127.0.0.1", 0)
    with pytest.raises(ObsOffline, match="não é o OBS"):
        await _open(server.sockets[0].getsockname()[1], SENHA_OBS)
    server.close()
    simulator.open()


@pytest.mark.parametrize(("host", "message"), [
    ("127.0.0.1:4455", "escrito errado"), ("::1", "escrito errado"), ("nao-existe.invalid", "Não achei o computador")])
async def test_endereco_digitado_errado_e_explicado(host, message):
    with pytest.raises(ObsOffline, match=message):
        await ObsClient.open(host, 4455, "", timeout_s=5, on_event=lambda *_: None)


async def test_erro_do_obs_vira_texto_em_portugues_e_lote_continua(obs):
    with pytest.raises(ObsRequestError, match="Não existe mais no OBS") as error:
        await obs.call("GetInputMute", inputName="não tem")
    assert error.value.code == 600
    bad, good = await obs.batch(("GetInputMute", {"inputName": "não tem"}), ("GetStudioModeEnabled", {}))
    assert not bad.ok
    assert good.get() == {"studioModeEnabled": False}


async def test_estado_lido(obs):
    state = obs.state
    assert obs.version == "32.2.2"
    assert [s.name for s in state.scenes] == ["CAM FRENTE", "CAM LADO"]
    assert state.program.name == "CAM FRENTE"
    assert state.preview is None
    webcam, mesa = state.source_by_name("Webcam da frente"), state.source_by_name("Áudio da mesa")
    assert (webcam.has_video, webcam.has_audio, webcam.kind) == (True, True, "dshow_input")
    assert (mesa.has_video, mesa.has_audio) == (False, True)


async def test_obs_fechado_e_reaberto(obs, simulator):
    simulator.close()
    await eventually(lambda: not obs.state.connected)
    assert "fechado" in obs.state.error
    with pytest.raises(ObsError):
        await obs.call("GetVersion")
    simulator.open()
    await eventually(lambda: obs.state.connected)
    assert obs.state.program.name == "CAM FRENTE"


async def test_senha_corrigida_na_tela_sistema(sim_env, monkeypatch):
    settings_store.save(settings_store.KEY_SYSTEM, settings_store.SystemConfig(obs_password="errada"))
    service = ObsService()
    await service.start()
    await eventually(lambda: "senha" in service.state.error)
    settings_store.save(settings_store.KEY_SYSTEM, settings_store.SystemConfig(obs_password=SENHA_OBS))
    await service.reconfigure()
    await eventually(lambda: service.state.connected)
    await service.stop()


async def test_espera_o_obs_terminar_de_abrir(obs, simulator):
    simulator.sim.not_ready = True
    waiting = asyncio.create_task(obs.call("GetStudioModeEnabled"))
    await eventually(lambda: sum(name == "GetStudioModeEnabled" for name, _ in simulator.sim.requests) > 2)
    simulator.sim.not_ready = False
    assert await waiting == {"studioModeEnabled": False}


async def test_estado_diz_que_o_obs_esta_abrindo(obs, simulator):
    simulator.sim.not_ready = True
    await eventually(lambda: "ainda está abrindo" in obs.state.error)
    simulator.sim.not_ready = False
    await eventually(lambda: obs.state.connected)


@pytest.mark.parametrize("restarted", [False, True])
async def test_obs_travado_na_troca_de_colecao_e_dito_com_todas_as_letras(obs, simulator, monkeypatch, restarted):
    """Às vezes o OBS nunca termina de trocar de coleção de cenas e responde "ainda não" para sempre: só reabrindo."""
    monkeypatch.setattr("app.obs.service.STUCK_S", 0.5)
    monkeypatch.setattr("app.obs.service.RETRY_S", 0.05)
    simulator.sim.not_ready = True
    if restarted:  # o serviço pode começar com o OBS já travado
        await obs.stop()
        await obs.start()
    await eventually(lambda: "ainda está abrindo" in obs.state.error)
    await eventually(lambda: obs.state.error == "O OBS travou ao trocar de coleção de cenas. Feche e abra o OBS.")
    simulator.sim.not_ready = False
    await eventually(lambda: obs.state.connected)
    simulator.sim.not_ready = True  # a contagem é de cada vez
    await eventually(lambda: not obs.state.connected)
    assert "ainda está abrindo" in obs.state.error


async def test_corte_do_operador_e_notado_ate_quando_o_obs_nao_avisa(obs, simulator):
    sim, changes, warned = simulator.sim, [], []
    obs.add_manual_listener(changes.append)
    obs.add_event_listener(lambda name, data: warned.append(data["sceneName"]) if name == "CurrentProgramSceneChanged" else None)
    third, lado = simulator.run(lambda: sim.add_scene("CAM TETO")), sim.scene("CAM LADO")
    sim.transition = "Esmaecer"
    sim.once("SceneTransitionStarted", lambda: sim.cut(lado.uuid))  # corta de novo no meio da transição
    simulator.run(lambda: sim.cut(third.uuid))
    await eventually(lambda: sim.running is None and changes)
    assert changes[-1].after.name == "CAM LADO"
    assert warned == []


async def test_corte_do_sistema_nao_conta_como_mexida(obs, simulator):
    changes = []
    obs.add_manual_listener(changes.append)
    lado, frente = obs.state.scene_by_name("CAM LADO"), obs.state.scene_by_name("CAM FRENTE")
    obs.detector.expect(lado.uuid)
    await obs.call("SetCurrentProgramScene", sceneUuid=lado.uuid)
    await eventually(lambda: obs.state.program == lado)
    assert changes == []
    # dentro da mesma tolerância, uma troca para outra cena é mexida, sim
    simulator.run(lambda: simulator.sim.cut(frente.uuid))
    await eventually(lambda: changes)
    assert changes[0].description == "cena no ar: CAM LADO → CAM FRENTE"


async def test_mede_o_som_das_fontes(obs, simulator):
    simulator.sim.levels["Áudio da mesa"] = 0.5
    mesa = obs.state.source_by_name("Áudio da mesa")
    assert await obs.levels(0.3) == {mesa.uuid: 0.5}  # a webcam não tem microfone
    simulator.sim.input("Áudio da mesa").muted = True
    await asyncio.sleep(0.1)  # deixa passar as medidas que já estavam a caminho
    assert await obs.levels(0.3) == {mesa.uuid: 0.0}
