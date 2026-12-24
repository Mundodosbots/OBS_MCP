from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

FIXTURES = Path(__file__).parent / "fixtures"
SENHA_OBS = "senha-do-obs-simulado"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Ambiente isolado: pastas temporárias, banco novo e migrado, cache de configurações limpo."""
    from app import settings_store
    from app.config import get_settings, reset_settings_cache
    from app.db.migrate import upgrade_to_head
    from app.db.session import get_engine, init_engine

    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setenv("SECRET_KEY", "teste-" + "x" * 40)
    monkeypatch.setenv("START_BACKGROUND_TASKS", "false")
    monkeypatch.setenv("LOG_TO_FILE", "false")
    monkeypatch.setenv("OBS_POLL_INTERVAL_S", "0.1")
    for name in ("PUBLIC_URL", "DATABASE_URL", "OBS_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("app.obs.service.RETRY_S", 0.05)
    monkeypatch.setattr("app.obs.service.RETRY_AUTH_S", 0.05)
    reset_settings_cache()
    settings = get_settings()
    settings.ensure_dirs()
    upgrade_to_head(settings.effective_database_url)
    init_engine(settings.effective_database_url)
    settings_store.clear_cache()
    yield settings
    settings_store.clear_cache()
    reset_settings_cache()
    get_engine().dispose()


@pytest.fixture
def simulator():
    """OBS de mentira com duas câmeras e o som da rádio dentro das cenas."""
    from app.obs.simulator import SimulatorThread, demo

    thread = SimulatorThread(demo(SENHA_OBS)).start()
    yield thread
    thread.stop()


@pytest.fixture
def sim_env(env, simulator, monkeypatch):
    """Ambiente com o endereço e a senha do OBS de mentira."""
    from app.config import reset_settings_cache

    monkeypatch.setenv("OBS_PORT", str(simulator.port))
    monkeypatch.setenv("OBS_PASSWORD", SENHA_OBS)
    reset_settings_cache()
    yield simulator


@pytest.fixture
async def obs(sim_env):
    """Serviço do OBS conectado ao OBS de mentira."""
    from app.obs.service import ObsService

    service = ObsService()
    await service.start()
    await eventually(lambda: service.state.connected)
    yield service
    await service.stop()


@pytest.fixture
async def services(sim_env, env, monkeypatch):
    """O sistema inteiro (menos o painel) ligado ao OBS de mentira, com câmeras escolhidas, cenas prontas e sem internet."""
    from app import settings_store
    from app.news import collector
    from app.obs import scenes
    from app.services import Services
    from app.settings_store import CameraRole, ObsRef, RolesConfig

    async def photo(_url: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 36), "navy").save(dest)
        return dest

    monkeypatch.setattr(collector, "download_to_jpeg", photo)
    settings_store.save(settings_store.KEY_ROLES, RolesConfig(
        cameras=[CameraRole(nome="CAM FRENTE"), CameraRole(nome="CAM LADO")], camera_padrao=ObsRef(nome="CAM FRENTE")))
    quick = {"tipo": "fade", "duracao_ms": 60}
    configure(noticia_ativa=False, patrocinador_ativo=False, transicao_entrada=quick, transicao_saida=quick)
    running = Services(env, news_transport=httpx.MockTransport(lambda _request: httpx.Response(503)))
    await running.start()
    await eventually(lambda: running.obs.state.connected)
    await scenes.prepare(running.obs)
    await running.obs.refresh()
    yield running
    await running.stop()


def configure(**changes: Any) -> None:
    """Muda só estes campos da configuração da automação."""
    from app import settings_store

    cfg = settings_store.automation().model_dump() | changes
    settings_store.save(settings_store.KEY_AUTOMATION, settings_store.AutomationConfig.model_validate(cfg))


async def eventually(check: Callable[[], Any | Awaitable[Any]], timeout_s: float = 10.0) -> Any:
    """Espera a condição ficar verdadeira. O prazo só serve para o teste não ficar preso."""
    async with asyncio.timeout(timeout_s):
        while True:
            result = check()
            if inspect.isawaitable(result):
                result = await result
            if result:
                return result
            await asyncio.sleep(0.01)


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()
