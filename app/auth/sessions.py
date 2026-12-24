"""Sessões do painel (cookie HttpOnly, servidor guarda só o hash)."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy.orm import Session

from app.auth.secrets_util import new_token, sha256_hex
from app.db.models import User, WebSession
from app.timeutil import now_utc

COOKIE_NAME = "obs_sessao"
IDLE_HOURS = 12
_TOUCH_EVERY = timedelta(seconds=60)


def create_session(session: Session, user: User, *, ip: str, user_agent: str) -> tuple[str, WebSession]:
    raw = new_token(nbytes=32)
    web = WebSession(
        id=sha256_hex(raw),
        user_id=user.id,
        csrf_token=new_token(nbytes=24),
        ip=ip[:64],
        user_agent=(user_agent or "")[:255],
    )
    session.add(web)
    session.flush()
    return raw, web


def load_session(session: Session, raw: str | None) -> tuple[WebSession, User] | None:
    if not raw or len(raw) > 200:
        return None
    web = session.get(WebSession, sha256_hex(raw))
    if web is None:
        return None
    now = now_utc()
    if now - web.last_seen_at > timedelta(hours=IDLE_HOURS):
        session.delete(web)
        return None
    user = session.get(User, web.user_id)
    if user is None or not user.active:
        session.delete(web)
        return None
    if now - web.last_seen_at > _TOUCH_EVERY:
        web.last_seen_at = now
    return web, user


def destroy_session(session: Session, raw: str | None) -> None:
    if not raw:
        return
    web = session.get(WebSession, sha256_hex(raw))
    if web is not None:
        session.delete(web)


def destroy_user_sessions(session: Session, user_id: int, *, keep: str | None = None) -> None:
    """Encerra as sessões do usuário. `keep` = cookie da sessão que continua (a de quem está pedindo)."""
    session.query(WebSession).filter(WebSession.user_id == user_id, WebSession.id != sha256_hex(keep or "")).delete()


def purge_expired(session: Session) -> None:
    cutoff = now_utc() - timedelta(hours=IDLE_HOURS)
    session.query(WebSession).filter(WebSession.last_seen_at < cutoff).delete()
