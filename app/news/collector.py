"""Coletor de notícias (RSS da categoria Destaques) com cache, ETag e reserva."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select

from app import settings_store
from app.db.models import NewsItem
from app.db.session import db_session
from app.net import USER_AGENT, DownloadError, fetch_public
from app.news.images import download
from app.news.parser import FeedEntry, extract_og_image, fold, normalize_title, parse_feed
from app.timeutil import now_local, now_utc, to_local

log = logging.getLogger(__name__)

MAX_PAGE_BYTES = 5 * 1024 * 1024
PREPARE_LIMIT_S = 60.0  # para escolher a notícia e baixar a foto, somando todas as tentativas
PREPARED_FOR = timedelta(minutes=10)  # depois disso escolhe de novo: pode ter saído notícia mais nova


@dataclass
class CollectorStatus:
    last_run_at: datetime | None = None
    last_success_at: datetime | None = None
    last_error: str = ""
    last_new_items: int = 0
    last_source: str = ""
    cache_validators: dict[str, tuple[str, str]] = field(default_factory=dict)


class NewsCollector:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.status = CollectorStatus()
        self._transport = transport
        self._lock = asyncio.Lock()

    async def _fetch(self, client: httpx.AsyncClient, url: str) -> tuple[list[FeedEntry], tuple[str, str] | None]:
        """Notícias do feed e a versão dele (ETag, Last-Modified). Sem mudança (304): lista vazia e None."""
        headers = {}
        etag, modified = self.status.cache_validators.get(url, ("", ""))
        if etag:
            headers["If-None-Match"] = etag
        if modified:
            headers["If-Modified-Since"] = modified
        response = await client.get(url, headers=headers)
        if response.status_code == 304:
            return [], None
        if response.status_code != 200:
            raise ValueError(f"o site respondeu com erro {response.status_code}")
        return parse_feed(response.content, url), (response.headers.get("ETag", ""), response.headers.get("Last-Modified", ""))

    async def collect_once(self) -> int:
        async with self._lock:
            cfg = settings_store.automation()
            self.status.last_run_at = now_utc()
            errors: list[str] = []
            entries: list[FeedEntry] = []
            versions: dict[str, tuple[str, str] | None] = {}
            async with httpx.AsyncClient(timeout=15, follow_redirects=True, transport=self._transport,
                                         headers={"User-Agent": USER_AGENT}) as client:
                for url in cfg.feeds:
                    try:
                        found, versions[url] = await self._fetch(client, url)
                    except Exception as exc:  # noqa: BLE001 - endereço errado, site fora, página que não é feed
                        errors.append(f"{url}: {_why(exc)}")
                        continue
                    self.status.last_source = url
                    entries.extend(found)
                if not versions and cfg.feed_reserva:
                    try:
                        found, versions[cfg.feed_reserva] = await self._fetch(client, cfg.feed_reserva)
                        self.status.last_source = cfg.feed_reserva + " (reserva)"
                        wanted = fold(cfg.feed_reserva_categoria)
                        entries.extend(e for e in found if any(fold(c) == wanted for c in e.categories))
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"{cfg.feed_reserva}: {_why(exc)}")

            if not versions:
                self.status.last_error = "; ".join(errors) or "nenhuma fonte configurada"
                log.warning("Coleta de notícias falhou (cache mantido): %s", self.status.last_error)
                return 0
            new_count = self._store(entries)
            # só depois de guardar: se a gravação falhar, a próxima coleta traz tudo de novo, em vez de "nada mudou"
            self.status.cache_validators.update({url: version for url, version in versions.items() if version})
            self.status.last_success_at = now_utc()
            self.status.last_error = "; ".join(errors)
            self.status.last_new_items = new_count
            if new_count:
                log.info("Coleta de notícias: %d novas", new_count)
            return new_count

    def _store(self, entries: list[FeedEntry]) -> int:
        new_count = 0
        with db_session() as session:
            for entry in entries:
                item = session.scalar(select(NewsItem).where(NewsItem.guid == entry.guid))
                if item is None:
                    session.add(
                        NewsItem(
                            guid=entry.guid,
                            source_url=self.status.last_source[:500],
                            title=entry.title,
                            link=entry.link,
                            published_at=entry.published_at,
                            description=entry.description,
                            image_url=entry.image_url,
                            categories=entry.categories,
                        )
                    )
                    new_count += 1
                else:
                    item.title = entry.title
                    item.link = entry.link
                    item.published_at = entry.published_at or item.published_at
                    item.description = entry.description
                    if entry.image_url:
                        item.image_url = entry.image_url
                    item.categories = entry.categories
                    item.fetched_at = now_utc()
        return new_count

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            minutes = 5
            try:
                await self.collect_once()
                minutes = settings_store.automation().coleta_intervalo_min
            except Exception:  # noqa: BLE001
                log.exception("Erro inesperado na coleta de notícias")
            try:
                await asyncio.wait_for(stop.wait(), timeout=minutes * 60)
            except TimeoutError:
                pass


def _why(exc: Exception) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "o site não respondeu a tempo"
    if isinstance(exc, httpx.ConnectError):
        return "não deu para conectar ao site"
    return str(exc) or type(exc).__name__


# ------------------------------------------------------------------ seleção
@dataclass
class PreparedNews:
    news_id: int
    title: str
    image_path: str
    prepared_at: datetime


def shown_today(item: NewsItem, today) -> bool:  # noqa: ANN001
    local = to_local(item.last_shown_at)
    return bool(local and local.date() == today)


def _recent_items() -> list[NewsItem]:
    """Notícias da janela de horas configurada, sem as bloqueadas, da mais nova para a mais antiga."""
    since = now_utc() - timedelta(hours=settings_store.automation().noticia_janela_horas)
    with db_session() as session:
        return list(
            session.scalars(
                select(NewsItem)
                .where(NewsItem.blocked.is_(False), NewsItem.published_at.is_not(None), NewsItem.published_at >= since)
                .order_by(NewsItem.published_at.desc(), NewsItem.id.desc())
            )
        )


def recent(limit: int) -> list[NewsItem]:
    """As mais novas, para os letreiros."""
    return _recent_items()[:limit]


def headlines(limit: int) -> list[str]:
    """Títulos para o letreiro do GC."""
    return [item.title for item in recent(limit)]


def ordered_candidates() -> list[NewsItem]:
    """Ordem de preferência: mais recente não exibida hoje; se todas já foram, a mais recente."""
    today = now_local().date()
    items = _recent_items()
    fresh = [i for i in items if not shown_today(i, today)]
    repeated = [i for i in items if shown_today(i, today)]
    return fresh + repeated


async def resolve_image_url(item: NewsItem) -> str:
    if item.image_url:
        return item.image_url
    cfg = settings_store.automation()
    if not cfg.buscar_imagem_na_pagina or not item.link:
        return ""
    try:
        url = extract_og_image(await fetch_public(item.link, max_bytes=MAX_PAGE_BYTES), item.link)
    except DownloadError:
        return ""
    if url:
        with db_session() as session:
            row = session.get(NewsItem, item.id)
            if row:
                row.image_url = url[:1000]
    return url


def choose_news(news_id: int | None = None) -> tuple[list[NewsItem], str]:
    """A notícia pedida ou, sem escolher, as da vez, na ordem. Lista vazia vem com o motivo."""
    if news_id is None:
        hours = settings_store.automation().noticia_janela_horas
        return ordered_candidates(), f"nenhuma notícia publicada nas últimas {hours} h"
    with db_session() as session:
        item = session.get(NewsItem, news_id)
    if item is None or item.blocked:
        return [], "notícia bloqueada" if item else "notícia não encontrada"
    return [item], ""


async def prepare_news(media_dir, news_id: int | None = None) -> tuple[PreparedNews | None, str]:  # noqa: ANN001
    """Escolhe a notícia e baixa a imagem. Devolve (preparada, motivo_se_falhou)."""
    cfg = settings_store.automation()
    candidates, reason = choose_news(news_id)
    if not candidates:
        return None, reason
    reasons: list[str] = []
    try:
        async with asyncio.timeout(PREPARE_LIMIT_S):
            for item in candidates[:5]:
                title = normalize_title(item.title, cfg.titulo_max_caracteres)
                url = await resolve_image_url(item)
                stamp = now_local().strftime("%Y%m%d_%H%M%S")
                dest = media_dir / "noticias" / f"noticia_{item.id}_{stamp}.jpg"
                if url:
                    try:
                        await download(url, dest)
                        return PreparedNews(item.id, title, str(dest), now_utc()), ""
                    except Exception as exc:  # noqa: BLE001
                        reasons.append(f"'{title[:40]}': {exc}")
                        continue
                if cfg.noticia_imagem_padrao:
                    return PreparedNews(item.id, title, cfg.noticia_imagem_padrao, now_utc()), ""
                reasons.append(f"'{title[:40]}': sem imagem")
    except TimeoutError:
        reasons.append("o site demorou demais")
    return None, "nenhuma notícia com imagem utilizável (" + "; ".join(reasons) + ")"


def still_good(prepared: PreparedNews) -> bool:
    """A notícia preparada ainda serve? Não, se já faz tempo ou se foi bloqueada ou exibida depois da escolha."""
    if now_utc() - prepared.prepared_at > PREPARED_FOR:
        return False
    with db_session() as session:
        item = session.get(NewsItem, prepared.news_id)
        return item is not None and not item.blocked and (
            item.last_shown_at is None or item.last_shown_at < prepared.prepared_at)


def mark_shown(news_id: int) -> None:
    with db_session() as session:
        item = session.get(NewsItem, news_id)
        if item:
            item.last_shown_at = now_utc()
            item.show_count = (item.show_count or 0) + 1


def cleanup_media(media_dir, days: int) -> int:  # noqa: ANN001
    cutoff = now_utc().timestamp() - days * 86400
    removed = 0
    folder = media_dir / "noticias"
    if not folder.is_dir():
        return 0
    for path in folder.glob("noticia_*"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed
