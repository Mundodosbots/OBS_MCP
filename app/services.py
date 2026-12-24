"""Contêiner dos serviços de longa duração (um processo só)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

import httpx

from app.auth import sessions, users
from app.auth.oauth.service import purge_expired as purge_oauth
from app.automation.airing import Airing
from app.automation.engine import AutomationEngine
from app.config import Settings
from app.db.session import db_session
from app.mcp.confirmation import ConfirmationStore
from app.news.collector import NewsCollector
from app.obs.gc import GcPublisher
from app.obs.service import ObsService
from app.obs.stream import StreamMonitor
from app.obs.switcher import Switcher
from app.timeutil import now_utc

log = logging.getLogger(__name__)

MAINTENANCE_EVERY_S = 3600


class Services:
    def __init__(self, settings: Settings, *, news_transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self.obs = ObsService()
        self.switcher = Switcher(self.obs)
        self.gc = GcPublisher(self.obs)
        self.stream = StreamMonitor(self.obs)
        self.engine = AutomationEngine(self.obs, Airing(self.obs, self.switcher, self.gc), media_dir=settings.media_dir)
        self.collector = NewsCollector(transport=news_transport)
        self.confirmations = ConfirmationStore()
        self.started_at = now_utc()
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task] = []

    async def start(self) -> None:
        self._stop.clear()
        await self.engine.start()
        await self.obs.start()
        for name, work in (("noticias", self.collector.run_forever(self._stop)), ("gc", self.gc.run_forever(self._stop)),
                           ("manutencao", self._maintenance())):
            self._run(name, work)

    def _run(self, name: str, work: Coroutine[Any, Any, None]) -> None:
        self._tasks.append(asyncio.create_task(work, name=name))

    async def stop(self) -> None:
        """A automação para primeiro: se houver uma inserção no ar, ela ainda precisa do OBS para voltar à câmera."""
        self._stop.set()
        await self.engine.stop()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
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
