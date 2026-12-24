"""Utilitários de data/hora. Banco sempre em UTC; regras de grade sempre no fuso local."""

from __future__ import annotations

from datetime import UTC, datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

from app.config import get_settings


@lru_cache(maxsize=4)
def _zone(name: str) -> ZoneInfo:
    return ZoneInfo(name)


def local_tz() -> ZoneInfo:
    return _zone(get_settings().timezone)


def now_utc() -> datetime:
    return datetime.now(UTC)


def now_local() -> datetime:
    return datetime.now(local_tz())


def to_local(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(local_tz())


def fmt_local(value: datetime | None, pattern: str = "%d/%m/%Y %H:%M:%S") -> str:
    local = to_local(value)
    return local.strftime(pattern) if local else "—"
