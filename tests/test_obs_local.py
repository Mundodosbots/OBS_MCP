"""Porta e senha lidas do próprio OBS deste PC, para ninguém precisar copiar."""

from __future__ import annotations

import json
import os
import time

import pytest

from app import __main__ as cli
from app import settings_store
from app.db.models import AuditLog
from app.db.session import db_session
from app.obs import local
from app.obs.client import ObsError
from tests.conftest import SENHA_OBS, act


@pytest.fixture
def install_obs(env):
    """`install_obs("joana", porta, senha)` = o OBS usado pela conta "joana" do Windows."""
    def install(user: str, port: int, password: str, *, enabled: bool = True, hours_ago: float = 0) -> None:
        root = local.USERS / user / "AppData" / "Roaming" / "obs-studio"
        config = root / "plugin_config" / "obs-websocket" / "config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"alerts_enabled": False, "auth_required": True, "first_load": False,
                                      "server_enabled": enabled, "server_password": password, "server_port": port}))
        (root / "logs").mkdir()
        used = time.time() - hours_ago * 3600
        os.utime(root / "logs", (used, used))

    return install


def test_um_botao_no_painel(panel, install_obs):
    assert "Não achei o OBS" in act(panel, "/sistema/obs/deste-pc")
    act(panel, "/sistema/obs", {"obs_port": "1", "obs_password": "errada"})
    install_obs("joana", panel.services.obs.connection.port, "x", enabled=False)
    assert "desligado" in act(panel, "/sistema/obs/deste-pc")
    install_obs("estudio", int(os.environ["OBS_PORT"]), SENHA_OBS)
    assert act(panel, "/sistema/obs/deste-pc").startswith("ok: Porta e senha lidas do OBS deste PC. Conectado ao OBS 32.2.2")
    assert panel.services.obs.state.connected
    assert SENHA_OBS not in panel.get("/sistema").text
    with db_session() as session:
        assert SENHA_OBS not in json.dumps([[r.args, r.detail] for r in session.query(AuditLog)])


async def test_vale_o_obs_que_responder(install_obs, simulator):
    install_obs("antigo", simulator.port, SENHA_OBS, hours_ago=5)
    install_obs("novo", simulator.port, "senha-velha", hours_ago=1)
    assert await local.adopt() == ""
    saved = settings_store.system()
    assert (saved.obs_host, saved.obs_port, saved.obs_password) == ("127.0.0.1", simulator.port, SENHA_OBS)


async def test_obs_fechado_fica_guardado_para_quando_abrir(install_obs, simulator):
    install_obs("antigo", 1, "a", hours_ago=5)
    install_obs("novo", simulator.port, SENHA_OBS)
    simulator.close()
    assert "fechado" in await local.adopt()
    assert settings_store.system().obs_password == SENHA_OBS  # o usado por último


async def test_configuracao_estragada_nao_conta(install_obs):
    install_obs("joana", 4455, "a")
    next(local.USERS.rglob("config.json")).write_text("{")
    with pytest.raises(ObsError, match="Não achei o OBS"):
        await local.adopt()


def test_pelo_instalador(install_obs, simulator, capsys):
    assert cli.main(["conectar-obs"]) == 1
    assert "Não achei o OBS" in capsys.readouterr().err
    install_obs("joana", simulator.port, SENHA_OBS)
    assert cli.main(["conectar-obs"]) == 0
    out = capsys.readouterr().out
    assert "O OBS respondeu" in out and SENHA_OBS not in out
