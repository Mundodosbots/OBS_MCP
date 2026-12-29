from __future__ import annotations

import asyncio
import inspect
import re
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from argon2 import PasswordHasher
from bs4 import BeautifulSoup
from PIL import Image

from app.arts import render
from app.auth import passwords

FIXTURES = Path(__file__).parent / "fixtures"
SENHA_OBS = "senha-do-obs-simulado"
SENHA_TESTE = "senha-de-teste-123"
REAL_HASHER = passwords._hasher  # o custo de produção (conferido em test_acesso.py)


@pytest.fixture(scope="session", autouse=True)
def cheap_passwords():
    """Argon2 é lento de propósito. Nos testes, o mesmo algoritmo com o custo mínimo."""
    passwords._hasher = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    passwords._DUMMY_HASH = passwords._hasher.hash("senha-ficticia")


@pytest.fixture(scope="session", autouse=True)
def patient_drawing():
    """Com o PC ocupado, desenhar uma arte pode passar do limite de produção."""
    render.RENDER_TIMEOUT_S = 120


@pytest.fixture(scope="session")
def ready_database(tmp_path_factory) -> Path:
    """Banco vazio já migrado. Cada teste ganha uma cópia: migrar do zero em cada um demoraria muito mais."""
    from app.db.migrate import upgrade_to_head

    path = tmp_path_factory.mktemp("banco") / "pronto.db"
    upgrade_to_head(f"sqlite:///{path.as_posix()}")
    return path


@pytest.fixture
def env(tmp_path, monkeypatch, ready_database):
    """Ambiente isolado: pastas temporárias, banco novo, cache de configurações limpo."""
    from app import settings_store
    from app.config import get_settings, reset_settings_cache
    from app.db.session import get_engine, init_engine

    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setenv("SECRET_KEY", "teste-" + "x" * 40)
    monkeypatch.setenv("START_BACKGROUND_TASKS", "false")
    monkeypatch.setenv("LOG_TO_FILE", "false")
    monkeypatch.setenv("OBS_POLL_INTERVAL_S", "0.1")
    for name in ("PUBLIC_URL", "DATABASE_URL", "OBS_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("app.obs.local.USERS", tmp_path / "Users")  # nunca o OBS de verdade de quem roda os testes
    monkeypatch.setattr("app.obs.service.RETRY_S", 0.05)
    monkeypatch.setattr("app.obs.service.RETRY_AUTH_S", 0.05)
    monkeypatch.setattr("app.obs.photo.NEWEST_S", 0.02)
    reset_settings_cache()
    settings = get_settings()
    settings.ensure_dirs()
    shutil.copyfile(ready_database, settings.data_dir / "obs_agente.db")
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
def no_internet(monkeypatch) -> httpx.MockTransport:
    """Nenhum teste sai para a internet: os feeds não respondem e a foto de uma notícia é sempre a mesma."""
    from app.news import collector

    async def photo(_url: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 36), "navy").save(dest)
        return dest

    monkeypatch.setattr(collector, "download", photo)
    return httpx.MockTransport(lambda _request: httpx.Response(503))


@pytest.fixture
def app_client(sim_env, env, no_internet):
    """O sistema inteiro pela web (painel, MCP e OAuth), com o OBS de mentira conectado e nada configurado ainda."""
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.ratelimit import reset_all
    from app.services import get_services

    reset_all()
    configure(montar_sozinho=False)  # o zelador tem os testes dele
    with TestClient(create_app(news_transport=no_internet)) as client:
        client.services = get_services()
        client.sim = sim_env.sim
        client.portal.call(client.services.start)
        client.portal.call(eventually, lambda: client.services.obs.state.connected)
        yield client


@pytest.fixture
def panel(app_client):
    """O mesmo, já com o superadmin 'diretora' dentro do painel."""
    make_user("diretora", "superadmin")
    assert login(app_client, "diretora").status_code == 303
    return app_client


@pytest.fixture
async def services(sim_env, env, no_internet):
    """O sistema inteiro (menos o painel) ligado ao OBS de mentira, com câmeras escolhidas, cenas prontas e sem internet."""
    from app.obs import scenes
    from app.services import Services

    choose_cameras()
    quick = {"tipo": "fade", "duracao_ms": 60}
    configure(montar_sozinho=False, noticia_ativa=False, patrocinador_ativo=False, transicao_entrada=quick, transicao_saida=quick)
    running = Services(env, news_transport=no_internet)
    await running.start()
    await eventually(lambda: running.obs.state.connected)
    await scenes.prepare(running.obs)
    await running.obs.refresh()
    yield running
    await running.stop()


@pytest.fixture
def pages(monkeypatch):
    """As telas em HTML respondem na hora, como se o navegador do OBS estivesse aberto nelas."""
    async def painted(_self, _screens, **_options) -> bool:
        return True

    monkeypatch.setattr("app.screens.watch.Screens.painted", painted)


def choose_cameras() -> None:
    from app import settings_store
    from app.settings_store import CameraRole, ObsRef, RolesConfig

    settings_store.save(settings_store.KEY_ROLES, RolesConfig(
        cameras=[CameraRole(nome="CAM FRENTE"), CameraRole(nome="CAM LADO")], camera_padrao=ObsRef(nome="CAM FRENTE")))


def prepare_obs(client) -> None:
    """O que os "Primeiros passos" fazem: câmeras escolhidas e cenas do sistema no OBS."""
    from app.obs import scenes

    choose_cameras()
    client.portal.call(scenes.prepare, client.services.obs)
    client.portal.call(client.services.obs.refresh)


def configure(**changes: Any) -> None:
    """Muda só estes campos da configuração da automação."""
    from app import settings_store

    cfg = settings_store.automation().model_dump() | changes
    settings_store.save(settings_store.KEY_AUTOMATION, settings_store.AutomationConfig.model_validate(cfg))


class Gate:
    """No lugar da espera com a inserção no ar: segura até `release()`."""

    def __init__(self) -> None:
        self.open, self.waiting = asyncio.Event(), False

    async def __call__(self, seconds: float) -> None:
        if seconds < 1:
            await asyncio.sleep(seconds)
            return
        self.waiting = True
        await self.open.wait()
        self.waiting = False

    def release(self) -> None:
        self.open.set()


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


def make_user(username: str, role: str, permissions: list[str] | None = None, password: str = SENHA_TESTE) -> int:
    from app.auth import users
    from app.db.session import db_session

    with db_session() as session:
        return users.create_user(session, actor=None, username=username, password=password, role=role,
                                 permissions=permissions).id


def make_token(user_id: int, name: str = "teste", permissions: list[str] | None = None) -> str:
    from app.auth import tokens
    from app.db.models import User
    from app.db.session import db_session

    with db_session() as session:
        raw, _token = tokens.create_personal_token(session, user=session.get(User, user_id), name=name,
                                                   permissions=permissions)
        return raw


def csrf_from(html: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', html)
    assert match, "campo csrf não encontrado na página"
    return match.group(1)


def login(client, username: str, password: str = SENHA_TESTE) -> httpx.Response:
    page = client.get("/login")
    return client.post("/login", data={"usuario": username, "senha": password, "csrf": csrf_from(page.text), "next": "/"},
                       follow_redirects=False)


def act(client, url: str, data: dict[str, Any] | None = None, files: Any = None) -> str:
    """Envia um formulário do painel como o navegador faria. Devolve o aviso que apareceu na página seguinte: 'ok: ...' ou
    'erro: ...'."""
    csrf = csrf_from(client.get("/conta").text)
    response = client.post(url, data={"csrf": csrf, **(data or {})}, files=files)
    assert response.status_code == 200, response.text[:800]
    page = BeautifulSoup(response.text, "html.parser")
    notice = page.select_one(".flash[role]")
    assert notice, response.text[:800]
    return f"{'ok' if 'ok' in notice['class'] else 'erro'}: {notice.get_text(strip=True)}"
