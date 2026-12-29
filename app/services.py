"""Contêiner dos serviços de longa duração (um processo só)."""

from __future__ import annotations

import asyncio
import logging

import httpx

from app.auth import sessions, users
from app.auth.oauth.service import purge_expired as purge_oauth
from app.automation.airing import Airing
from app.automation.engine import AutomationEngine
from app.automation.keeper import Keeper
from app.backup import BackupService
from app.config import Settings
from app.db.session import db_session
from app.mcp.confirmation import ConfirmationStore
from app.news.collector import NewsCollector
from app.obs.gc import GcPublisher
from app.obs.service import ObsService
from app.obs.stream import StreamMonitor
from app.obs.switcher import Switcher
from app.programs.director import Director
from app.screens.overlay import Overlay
from app.screens.song import SongWatcher
from app.screens.watch import Screens
from app.screens.weather import WeatherWatcher
from app.tasks import BackgroundTasks
from app.timeutil import now_utc

log = logging.getLogger(__name__)

MAINTENANCE_EVERY_S = 3600


class Services:
    def __init__(self, settings: Settings, *, news_transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self.obs = ObsService()
        self.gc = GcPublisher(self.obs)
        self.switcher = Switcher(self.obs, self.gc)
        self.stream = StreamMonitor(self.obs)
        self.engine = AutomationEngine(self.obs, Airing(self.obs, self.switcher, self.gc), media_dir=settings.media_dir)
        self.building = asyncio.Lock()  # duas pessoas (ou o zelador) não montam cenas ao mesmo tempo
        self.screens = Screens(self)
        self.overlay = Overlay(self)
        self.engine.on_panic = self.overlay.stop
        self.director = Director(self)
        self.song = SongWatcher()
        self.weather = WeatherWatcher()
        self.keeper = Keeper(self)
        self.collector = NewsCollector(transport=news_transport)
        self.confirmations = ConfirmationStore()
        self.backup = BackupService(settings)
        self.started_at = now_utc()
        self._stop = asyncio.Event()
        self._tasks = BackgroundTasks()

    async def start(self) -> None:
        self._stop.clear()
        await self.engine.start()
        await self.obs.start()
        self._tasks.spawn(self.collector.run_forever(self._stop), "noticias")
        self._tasks.spawn(self.gc.run_forever(self._stop), "gc")
        self._tasks.spawn(self.keeper.run_forever(self._stop), "zelador")
        self._tasks.spawn(self.screens.run_forever(self._stop), "telas")
        self._tasks.spawn(self.director.run_forever(self._stop), "programas")
        self._tasks.spawn(self.song.run_forever(self._stop), "musica")
        self._tasks.spawn(self.weather.run_forever(self._stop), "tempo")
        self._tasks.spawn(self._maintenance(), "manutencao")
        self._tasks.spawn(self.backup.run_forever(self._stop), "copia-diaria")

    async def stop(self) -> None:
        """A automação para antes do OBS: se houver uma inserção no ar, ela ainda precisa dele para voltar à câmera."""
        self._stop.set()
        # juntos: o Windows dá um prazo para tudo parar
        await asyncio.gather(self.engine.stop(), self.overlay.close(), self.backup.stop())
        await self._tasks.cancel()
        await self.obs.stop()

    async def _maintenance(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.to_thread(self._purge)
            except Exception:  # noqa: BLE001
                log.exception("Falha na manutenção periódica")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=MAINTENANCE_EVERY_S)
            except TimeoutError:
                pass

    @staticmethod
    def _purge() -> None:
        with db_session() as session:
            sessions.purge_expired(session)
            users.purge_old_attempts(session)
            purge_oauth(session)


_services: Services | None = None


def set_services(services: Services | None) -> None:
    global _services
    _services = services


def get_services() -> Services:
    if _services is None:
        raise RuntimeError("Serviços não inicializados")
    return _services
