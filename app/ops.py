"""Notícias, patrocinadores, exibições e configurações: o que o painel e o Claude têm em comum.

Permissão, confirmação e auditoria ficam com quem chama. Os comandos do OBS ficam em `app/control.py`.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select

from app import settings_store
from app.arts.service import ArtError
from app.auth.passwords import WeakPassword
from app.auth.tokens import TokenError
from app.auth.users import UserError
from app.automation import scheduler
from app.automation.engine import PreconditionFailed
from app.backup import BackupError
from app.db.models import DisplayLog, NewsItem, Sponsor
from app.db.session import db_session
from app.news.collector import ordered_candidates, shown_today
from app.news.images import ImageError
from app.obs.client import ObsError
from app.services import Services
from app.settings_store import AutomationConfig, GcConfig
from app.sponsors import service as sponsors
from app.sponsors.service import SponsorError
from app.timeutil import local_tz, now_local, now_utc, to_local
from app.validation import explain


class OpError(Exception):
    """Erro com texto pronto para mostrar ao usuário."""


# Erros que já trazem o texto certo: o painel e o MCP só repassam.
FRIENDLY_ERRORS = (OpError, ObsError, PreconditionFailed, SponsorError, ArtError, ImageError, BackupError, UserError,
                   WeakPassword, TokenError)


# ------------------------------------------------------------------ notícias
def news_list(limit: int = 30) -> list[dict[str, Any]]:
    cfg = settings_store.automation()
    today = now_local().date()
    since = now_utc() - timedelta(hours=cfg.noticia_janela_horas)
    candidates = {item.id for item in ordered_candidates()}
    with db_session() as session:
        items = list(session.scalars(select(NewsItem).order_by(NewsItem.published_at.desc()).limit(limit)))
    return [{
        "id": item.id,
        "titulo": item.title,
        "publicada_em": to_local(item.published_at).strftime("%d/%m %H:%M") if item.published_at else None,
        "link": item.link,
        "imagem": item.image_url or None,
        "exibida_hoje": shown_today(item, today),
        "exibicoes": item.show_count,
        "bloqueada": item.blocked,
        "dentro_da_janela": bool(item.published_at and item.published_at >= since),
        "elegivel": item.id in candidates,
    } for item in items]


def news_set_blocked(news_id: int, blocked: bool, username: str) -> str:
    with db_session() as session:
        item = session.get(NewsItem, news_id)
        if item is None:
            raise OpError(f"Notícia {news_id} não encontrada.")
        item.blocked = blocked
        item.blocked_by = username if blocked else ""
        title = item.title
    return f"Notícia {'bloqueada' if blocked else 'desbloqueada'}: {title}"


# ------------------------------------------------------------ patrocinadores
def sponsor_status(sponsor: Sponsor) -> str:
    """Por que está, ou não está, no rodízio: ok, inativo, fora da validade, sem arquivo ou com defeito."""
    if not sponsor.active:
        return "inativo"
    if not sponsors.is_valid_on(sponsor, now_local().date()):
        return "fora da validade"
    if sponsor.material_type == "arquivo" and not sponsor.file_path:
        return "sem arquivo"
    return "com defeito" if sponsor.last_failure else "ok"


def sponsor_dict(sponsor: Sponsor) -> dict[str, Any]:
    aside = sponsor.aside_until if sponsor.aside_until and sponsor.aside_until > now_utc() else None
    return {
        "id": sponsor.id,
        "nome": sponsor.name,
        "ativo": sponsor.active,
        "situacao": sponsor_status(sponsor),
        "defeito": sponsor.last_failure or None,
        "fora_do_rodizio_ate": f"{to_local(aside):%H:%M}" if aside else None,
        "frase": sponsor.phrase,
        "telefone": sponsor.phone,
        "instagram": sponsor.instagram,
        "tipo_material": sponsor.material_type,
        "cena": sponsor.scene_name or None,
        "arquivo": Path(sponsor.file_path).name or None,
        "logo": bool(sponsor.logo_path),
        "duracao_s": sponsor.duration_s,
        "validade": {
            "inicio": sponsor.valid_from.isoformat() if sponsor.valid_from else None,
            "fim": sponsor.valid_until.isoformat() if sponsor.valid_until else None,
        },
        "exibicoes": sponsor.show_count,
        "ultima_exibicao": to_local(sponsor.last_shown_at).strftime("%d/%m %H:%M") if sponsor.last_shown_at else None,
    }


# ----------------------------------------------------------------- histórico
def display_history(start: date, end: date, *, sponsor_id: int | None = None, kind: str | None = None,
                    limit: int | None = None) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """As exibições do período, da mais nova para a mais velha (até `limit`), e quantas houve de cada resultado (todas)."""
    midnight, tz = datetime.min.time(), local_tz()
    end = min(end, date.max - timedelta(days=1))
    where = [DisplayLog.started_at >= datetime.combine(start, midnight, tz),
             DisplayLog.started_at < datetime.combine(end + timedelta(days=1), midnight, tz)]
    if sponsor_id is not None:
        where.append(DisplayLog.sponsor_id == sponsor_id)
    if kind:
        where.append(DisplayLog.kind == kind)
    with db_session() as session:
        rows = list(session.scalars(select(DisplayLog).where(*where).order_by(DisplayLog.started_at.desc()).limit(limit)))
        totals = {result: count for result, count in session.execute(
            select(DisplayLog.result, func.count()).where(*where).group_by(DisplayLog.result))}
    return [{
        "id": r.id,
        "inicio": to_local(r.started_at).strftime("%d/%m/%Y %H:%M:%S"),
        "fim": to_local(r.ended_at).strftime("%d/%m/%Y %H:%M:%S") if r.ended_at else None,
        "tipo": r.kind,
        "origem": r.trigger,
        "item": r.item_title,
        "patrocinador": r.sponsor_name or None,
        "programa": r.program_name or None,
        "resultado": r.result,
        "motivo": r.reason or None,
        "duracao_s": r.duration_s,
    } for r in rows], totals


# ------------------------------------------------------------- configurações
def configure_automation(changes: dict[str, Any]) -> AutomationConfig:
    """Muda só os campos dados e guarda. Nada é guardado se um deles for inválido."""
    if unknown := set(changes) - set(AutomationConfig.model_fields):
        raise OpError(f"Campos que não existem: {', '.join(sorted(unknown))}.")
    current = settings_store.automation().model_dump()
    for key, value in changes.items():
        both = isinstance(value, dict) and isinstance(current[key], dict)
        current[key] = current[key] | value if both else value
    try:
        cfg = AutomationConfig.model_validate(current)
    except ValidationError as exc:
        raise OpError(f"Nada foi salvo. {explain(exc)}.") from exc
    if problem := scheduler.conflict(cfg):
        raise OpError(f"Nada foi salvo: {problem}.")
    settings_store.save(settings_store.KEY_AUTOMATION, cfg, changed=changes)
    return cfg


async def configure_gc(services: Services, changes: dict[str, Any]) -> str:
    try:
        cfg = GcConfig.model_validate(settings_store.gc().model_dump() | changes)
    except ValidationError as exc:
        raise OpError(f"Nada foi salvo. {explain(exc)}.") from exc
    settings_store.save(settings_store.KEY_GC, cfg, changed=changes)
    if await services.gc.publish():
        return "GC atualizado."
    return f"Guardado, mas ainda não chegou na tela: {services.gc.error or services.obs.state.error}"
