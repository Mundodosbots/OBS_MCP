"""Configuração de logs: console + arquivo rotativo em data/logs/app.log."""

from __future__ import annotations

import logging
import logging.handlers

from app.config import Settings

_configured = False


def setup_logging(settings: Settings) -> None:
    global _configured
    if _configured:
        return
    _configured = True
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(settings.log_level.upper())

    if settings.log_to_console or not settings.log_to_file:
        console = logging.StreamHandler()
        console.setFormatter(fmt)
        root.addHandler(console)

    if settings.log_to_file:
        file_handler = logging.handlers.RotatingFileHandler(
            settings.logs_dir / "app.log", maxBytes=5 * 1024 * 1024, backupCount=10, encoding="utf-8"
        )
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)

    for noisy in ("httpx", "httpcore", "mcp", "sse_starlette", "multipart"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
