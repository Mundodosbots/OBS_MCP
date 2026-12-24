"""Cálculo dos horários dos blocos (funções puras, fáceis de testar)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.settings_store import AutomationConfig

KINDS = ("noticia", "patrocinador")


def block_start(now: datetime, block_minutes: int) -> datetime:
    """Início do bloco alinhado ao relógio local (ex.: :00, :20, :40)."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    minutes = (now - midnight).total_seconds() // 60
    start_minutes = int(minutes // block_minutes) * block_minutes
    return midnight + timedelta(minutes=start_minutes)


@dataclass(frozen=True)
class SlotTimes:
    kind: str
    block: datetime
    due: datetime
    deadline: datetime


def slot_times(block: datetime, kind: str, cfg: AutomationConfig) -> SlotTimes:
    offset = cfg.noticia_offset_min if kind == "noticia" else cfg.patrocinador_offset_min
    due = block + timedelta(minutes=offset)
    deadline = block + timedelta(minutes=max(cfg.limite_tentativa_min, offset))
    return SlotTimes(kind, block, due, deadline)


def enabled(kind: str, cfg: AutomationConfig) -> bool:
    return cfg.noticia_ativa if kind == "noticia" else cfg.patrocinador_ativo


def upcoming(now: datetime, cfg: AutomationConfig, *, count: int = 4) -> list[SlotTimes]:
    """Próximos horários programados (a partir de agora)."""
    result: list[SlotTimes] = []
    block = block_start(now, cfg.bloco_minutos)
    for _ in range(10):
        for kind in KINDS:
            if not enabled(kind, cfg):
                continue
            slot = slot_times(block, kind, cfg)
            if slot.due >= now:
                result.append(slot)
        if len(result) >= count:
            break
        block = block + timedelta(minutes=cfg.bloco_minutos)
    result.sort(key=lambda s: s.due)
    return result[:count]
