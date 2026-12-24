"""Regras de usuários: criação, edição, login com bloqueio por tentativas."""

from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.passwords import hash_password, needs_rehash, verify_password
from app.auth.permissions import (
    ALL_PERMISSIONS,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_SUPERADMIN,
    Principal,
    can_manage,
    grantable,
    permissions_for,
)
from app.db.models import LoginAttempt, User
from app.timeutil import now_utc

USERNAME_RE = re.compile(r"^[a-zA-Z0-9._-]{3,64}$")
MAX_FAILURES = 5
LOCK_MINUTES = 15


class UserError(ValueError):
    pass


def normalize_username(username: str) -> str:
    return username.strip().lower()


def check_username(username: str) -> str:
    username = normalize_username(username)
    if not USERNAME_RE.match(username):
        raise UserError("O nome de usuário tem de 3 a 64 letras (sem acento), números, ponto, hífen ou sublinhado, e não "
                        "leva espaço.")
    return username


def principal_for_user(user: User, *, kind: str, credential_id: str = "", label: str = "", ip: str = "",
                       restrict: list[str] | None = None) -> Principal:
    perms = permissions_for(user.role, user.permissions)
    if restrict is not None:
        perms = perms & frozenset(restrict)
    return Principal(
        user_id=user.id,
        username=user.username,
        role=user.role,
        permissions=perms,
        credential_kind=kind,
        credential_id=credential_id,
        credential_label=label,
        ip=ip,
    )


def count_active_superadmins(session: Session) -> int:
    return session.scalar(
        select(func.count()).select_from(User).where(User.role == ROLE_SUPERADMIN, User.active.is_(True))
    ) or 0


def create_user(
    session: Session,
    *,
    actor: Principal | None,
    username: str,
    password: str,
    role: str,
    permissions: list[str] | None = None,
    display_name: str = "",
) -> User:
    username = check_username(username)
    if role not in (ROLE_SUPERADMIN, ROLE_ADMIN, ROLE_OPERATOR):
        raise UserError("Papel inválido.")
    if actor is not None and not can_manage(actor, role):
        raise UserError("Você não tem permissão para criar usuários com esse papel.")
    if session.scalar(select(User).where(User.username == username)):
        raise UserError("Já existe um usuário com esse nome.")
    perms = _clean_permissions(actor, role, permissions)
    user = User(
        username=username,
        display_name=display_name.strip()[:120],
        password_hash=hash_password(password),
        role=role,
        permissions=perms,
        active=True,
        created_by_id=actor.user_id if actor else None,
    )
    session.add(user)
    session.flush()
    return user


def _clean_permissions(actor: Principal | None, role: str, permissions: list[str] | None) -> list[str]:
    if role != ROLE_OPERATOR:
        return []
    wanted = {p for p in (permissions or []) if p in ALL_PERMISSIONS and p != "sistema"}
    if actor is not None:
        allowed = grantable(actor)
        denied = wanted - allowed
        if denied:
            raise UserError("Você só pode dar permissões que você mesmo tem: " + ", ".join(sorted(denied)))
    return sorted(wanted)


def update_user(
    session: Session,
    *,
    actor: Principal,
    user: User,
    display_name: str | None = None,
    role: str | None = None,
    permissions: list[str] | None = None,
    active: bool | None = None,
    new_password: str | None = None,
) -> User:
    is_self = actor.user_id == user.id
    if not is_self and not can_manage(actor, user.role):
        raise UserError("Você não tem permissão para editar esse usuário.")
    if role is not None and role != user.role:
        if is_self:
            raise UserError("Você não pode mudar o seu próprio papel.")
        if not can_manage(actor, role):
            raise UserError("Você não tem permissão para dar esse papel.")
        if user.role == ROLE_SUPERADMIN and count_active_superadmins(session) <= 1:
            raise UserError("É preciso existir pelo menos um superadmin ativo.")
        user.role = role
    if permissions is not None and user.role == ROLE_OPERATOR:
        current = set(user.permissions or [])
        wanted = {p for p in permissions if p in ALL_PERMISSIONS and p != "sistema"}
        if wanted != current:
            if is_self and actor.role == ROLE_OPERATOR:
                raise UserError("Você não pode mudar as suas próprias permissões.")
            denied = (wanted ^ current) - grantable(actor)
            if denied:
                raise UserError("Você só pode dar ou tirar permissões que você mesmo tem: " + ", ".join(sorted(denied)))
            user.permissions = sorted(wanted)
    if active is not None and active != user.active:
        if is_self and not active:
            raise UserError("Você não pode desativar a si mesmo.")
        if not active and user.role == ROLE_SUPERADMIN and count_active_superadmins(session) <= 1:
            raise UserError("É preciso existir pelo menos um superadmin ativo.")
        user.active = active
    if display_name is not None:
        user.display_name = display_name.strip()[:120]
    if new_password:
        user.password_hash = hash_password(new_password)
    return user


def is_locked(session: Session, username: str, ip: str) -> bool:
    since = now_utc() - timedelta(minutes=LOCK_MINUTES)
    last_success = session.scalar(
        select(func.max(LoginAttempt.created_at)).where(
            LoginAttempt.username == username, LoginAttempt.ip == ip, LoginAttempt.success.is_(True)
        )
    )
    if last_success and last_success > since:
        since = last_success
    failures = session.scalar(
        select(func.count())
        .select_from(LoginAttempt)
        .where(
            LoginAttempt.username == username,
            LoginAttempt.ip == ip,
            LoginAttempt.success.is_(False),
            LoginAttempt.created_at > since,
        )
    ) or 0
    return failures >= MAX_FAILURES


class LoginResult:
    def __init__(self, user: User | None, error: str = "") -> None:
        self.user = user
        self.error = error


def authenticate(session: Session, username: str, password: str, ip: str) -> LoginResult:
    username = normalize_username(username)
    if is_locked(session, username, ip):
        return LoginResult(None, f"Muitas tentativas erradas. Tente de novo em {LOCK_MINUTES} minutos.")
    user = session.scalar(select(User).where(User.username == username))
    ok = verify_password(user.password_hash if user else None, password)
    if not ok or user is None or not user.active:
        session.add(LoginAttempt(username=username, ip=ip, success=False))
        session.flush()
        return LoginResult(None, "Usuário ou senha incorretos.")
    session.add(LoginAttempt(username=username, ip=ip, success=True))
    user.last_login_at = now_utc()
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    return LoginResult(user)


def purge_old_attempts(session: Session, days: int = 30) -> None:
    cutoff = now_utc() - timedelta(days=days)
    session.query(LoginAttempt).filter(LoginAttempt.created_at < cutoff).delete()
