"""Cálculo dos horários dos blocos (funções puras, fáceis de testar)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.settings_store import AutomationConfig

KINDS = ("noticia", "patrocinador")


def block_start(now: datetime, block_minutes: int) -> datetime:
    """Início do bloco alinhado ao relógio local (ex.: :00, :10, :20)."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    minutes = (now - midnight).total_seconds() // 60
    start_minutes = int(minutes // block_minutes) * block_minutes
    return midnight + timedelta(minutes=start_minutes)


def previous_block(block: datetime, block_minutes: int) -> datetime:
    """O último bloco do dia é mais curto quando o tamanho não divide as 24 h (ex.: de 50 em 50 minutos)."""
    return block_start(block - timedelta(minutes=1), block_minutes)


def next_block(block: datetime, block_minutes: int) -> datetime:
    return block_start(block + timedelta(minutes=block_minutes), block_minutes)


@dataclass(frozen=True)
class SlotTimes:
    kind: str
    block: datetime
    due: datetime
    deadline: datetime


def slot_times(block: datetime, kind: str, cfg: AutomationConfig) -> SlotTimes:
    offset = cfg.noticia_offset_min if kind == "noticia" else cfg.patrocinador_offset_min
    return SlotTimes(kind, block, block + timedelta(minutes=offset), block + timedelta(minutes=cfg.limite_tentativa_min))


def enabled(kind: str, cfg: AutomationConfig) -> bool:
    return cfg.noticia_ativa if kind == "noticia" else cfg.patrocinador_ativo


def describe(cfg: AutomationConfig) -> str:
    """O que entra com o modo automático ligado, para a pergunta antes de ligar."""
    parts = [f"1 {label} no minuto {minute:g}".replace(".", ",") for label, on, minute in (
        ("notícia", cfg.noticia_ativa, cfg.noticia_offset_min),
        ("patrocinador", cfg.patrocinador_ativo, cfg.patrocinador_offset_min)) if on]
    if not parts:
        return "nada vai entrar, porque a notícia e o patrocinador estão desmarcados em Automação"
    return f"a cada {cfg.bloco_minutos} minutos: {' e '.join(parts)}"


def conflict(cfg: AutomationConfig) -> str:
    """Por que, com estes tempos, algo nunca entraria no ar. Vazio = os tempos servem."""
    for label, on, minute in (("da notícia", cfg.noticia_ativa, cfg.noticia_offset_min),
                              ("do patrocinador", cfg.patrocinador_ativo, cfg.patrocinador_offset_min)):
        if on and not minute < cfg.limite_tentativa_min <= cfg.bloco_minutos:
            return (f"o limite para tentar (minuto {cfg.limite_tentativa_min:g}) precisa ser maior que o minuto {label} "
                    f"({minute:g}) e caber no bloco ({cfg.bloco_minutos} minutos)").replace(".", ",")
    return ""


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
        block = next_block(block, cfg.bloco_minutos)
    result.sort(key=lambda s: s.due)
    return result[:count]
