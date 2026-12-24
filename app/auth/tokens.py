"""Tokens pessoais (`obs_pat_...`) e validação de credenciais Bearer do endpoint /mcp."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.permissions import Principal, permissions_for
from app.auth.secrets_util import hint, new_token, sha256_hex
from app.auth.users import principal_for_user
from app.db.models import OAuthClient, OAuthToken, PersonalToken, User
from app.timeutil import now_utc

PAT_PREFIX = "obs_pat_"
OAUTH_ACCESS_PREFIX = "obs_oat_"
OAUTH_REFRESH_PREFIX = "obs_ort_"
_TOUCH_EVERY = timedelta(seconds=60)


class TokenError(ValueError):
    pass


def create_personal_token(
    session: Session,
    *,
    user: User,
    name: str,
    permissions: list[str] | None = None,
    expires_at: datetime | None = None,
) -> tuple[str, PersonalToken]:
    name = name.strip()[:120]
    if not name:
        raise TokenError("Dê um nome ao token (ex.: 'Claude do escritório').")
    if permissions is not None:
        allowed = permissions_for(user.role, user.permissions)
        invalid = set(permissions) - allowed
        if invalid:
            raise TokenError("O token não pode ter permissões que o usuário não tem: " + ", ".join(sorted(invalid)))
        permissions = sorted(set(permissions))
    raw = new_token(PAT_PREFIX, 32)
    token = PersonalToken(
        user_id=user.id,
        name=name,
        token_hash=sha256_hex(raw),
        token_hint=hint(raw),
        permissions=permissions,
        expires_at=expires_at,
    )
    session.add(token)
    session.flush()
    return raw, token


def revoke_personal_token(session: Session, token: PersonalToken) -> None:
    if token.revoked_at is None:
        token.revoked_at = now_utc()


def principal_from_bearer(session: Session, raw: str, *, ip: str, resource_ok) -> Principal | None:  # noqa: ANN001
    """Valida um token pessoal ou um access token OAuth. `resource_ok(resource)` valida a audiência."""
    raw = raw.strip()
    if not raw or len(raw) > 300:
        return None
    now = now_utc()
    digest = sha256_hex(raw)
    if raw.startswith(PAT_PREFIX):
        token = session.scalar(select(PersonalToken).where(PersonalToken.token_hash == digest))
        if token is None or token.revoked_at is not None:
            return None
        if token.expires_at is not None and token.expires_at <= now:
            return None
        user = session.get(User, token.user_id)
        if user is None or not user.active:
            return None
        if token.last_used_at is None or now - token.last_used_at > _TOUCH_EVERY or token.last_used_ip != ip:
            token.last_used_at = now
            token.last_used_ip = ip[:64]
        return principal_for_user(
            user, kind="token", credential_id=str(token.id), label=token.name, ip=ip, restrict=token.permissions
        )
    if raw.startswith(OAUTH_ACCESS_PREFIX):
        token = session.scalar(select(OAuthToken).where(OAuthToken.access_hash == digest))
        if token is None or token.revoked_at is not None or token.access_expires_at <= now:
            return None
        if not resource_ok(token.resource):
            return None
        user = session.get(User, token.user_id)
        if user is None or not user.active:
            return None
        if token.last_used_at is None or now - token.last_used_at > _TOUCH_EVERY:
            token.last_used_at = now
        client = session.scalar(select(OAuthClient).where(OAuthClient.client_id == token.client_id))
        label = client.client_name if client and client.client_name else token.client_id
        # A credencial é a conexão, não o token: o token troca de hora em hora e uma confirmação pendente tem
        # que continuar valendo depois da troca.
        return principal_for_user(user, kind="oauth", credential_id=token.family_id, label=label, ip=ip)
    return None
