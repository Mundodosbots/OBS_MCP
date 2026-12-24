"""Servidor de autorização OAuth 2.1 (para o conector personalizado do Claude).

- Dynamic Client Registration (RFC 7591)
- Authorization Code + PKCE S256 obrigatório
- Refresh token com rotação e detecção de reuso
- Revogação (RFC 7009)
- Tokens vinculados ao recurso (RFC 8707)
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.secrets_util import new_token, safe_equals, sha256_hex
from app.auth.tokens import OAUTH_ACCESS_PREFIX, OAUTH_REFRESH_PREFIX
from app.db.models import OAuthAuthCode, OAuthClient, OAuthToken, User
from app.timeutil import now_utc

ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=30)
CODE_TTL = timedelta(minutes=10)
SCOPE = "obs"
MAX_CLIENTS = 500
SUPPORTED_AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9\-_]{43,128}$")


class OAuthError(Exception):
    def __init__(self, error: str, description: str, status: int = 400) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status

    def to_json(self) -> dict[str, str]:
        return {"error": self.error, "error_description": self.description}


# ------------------------------------------------------------ registro (DCR)
def valid_redirect_uri(uri: str) -> bool:
    if not uri or len(uri) > 2000 or "#" in uri:
        return False
    try:
        parts = urlsplit(uri)
    except ValueError:  # endereço malformado, como http://[::1
        return False
    if parts.scheme == "https" and parts.hostname:
        return True
    return parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1")


def register_client(session: Session, metadata: dict[str, Any]) -> tuple[OAuthClient, str | None]:
    if not isinstance(metadata, dict):
        raise OAuthError("invalid_client_metadata", "corpo JSON inválido")
    uris = metadata.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
        raise OAuthError("invalid_redirect_uri", "redirect_uris é obrigatório (lista de URLs)")
    if len(uris) > 10:
        raise OAuthError("invalid_redirect_uri", "redirect_uris demais")
    for uri in uris:
        if not valid_redirect_uri(uri):
            raise OAuthError("invalid_redirect_uri", f"redirect_uri não permitido: {uri} (use HTTPS ou loopback)")
    method = metadata.get("token_endpoint_auth_method") or "client_secret_basic"
    if method not in SUPPORTED_AUTH_METHODS:
        raise OAuthError("invalid_client_metadata", f"token_endpoint_auth_method não suportado: {method}")
    grant_types = metadata.get("grant_types") or ["authorization_code"]
    if not isinstance(grant_types, list) or any(g not in ("authorization_code", "refresh_token") for g in grant_types):
        raise OAuthError("invalid_client_metadata", "grant_types suportados: authorization_code, refresh_token")
    response_types = metadata.get("response_types") or ["code"]
    if response_types != ["code"]:
        raise OAuthError("invalid_client_metadata", "response_types suportado: code")
    if not _has_room(session):
        # O registro é público: quem se registrou e nunca conectou não pode tomar o lugar de quem vai conectar.
        session.query(OAuthClient).filter(OAuthClient.last_used_at.is_(None),
                                          OAuthClient.created_at < now_utc() - CODE_TTL).delete()
        if not _has_room(session):
            raise OAuthError("invalid_client_metadata", "limite de clientes registrados atingido", 400)

    client_id = "obs_cli_" + secrets.token_urlsafe(18)
    secret = None
    secret_hash = None
    if method != "none":
        secret = new_token("obs_cs_", 32)
        secret_hash = sha256_hex(secret)
    name = str(metadata.get("client_name") or "")[:200]
    client = OAuthClient(
        client_id=client_id,
        client_secret_hash=secret_hash,
        client_name=name,
        redirect_uris=uris,
        grant_types=sorted(set(grant_types) | {"authorization_code"}),
        token_endpoint_auth_method=method,
        scope=SCOPE,
    )
    session.add(client)
    session.flush()
    return client, secret


def _has_room(session: Session) -> bool:
    return (session.scalar(select(func.count()).select_from(OAuthClient)) or 0) < MAX_CLIENTS


def client_registration_response(client: OAuthClient, secret: str | None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "client_id": client.client_id,
        "client_id_issued_at": int(client.created_at.timestamp()),
        "redirect_uris": client.redirect_uris,
        "token_endpoint_auth_method": client.token_endpoint_auth_method,
        "grant_types": client.grant_types,
        "response_types": ["code"],
        "scope": client.scope,
    }
    if client.client_name:
        data["client_name"] = client.client_name
    if secret:
        data["client_secret"] = secret
        data["client_secret_expires_at"] = 0
    return data


def get_client(session: Session, client_id: str | None) -> OAuthClient | None:
    if not client_id or len(client_id) > 80:
        return None
    return session.scalar(select(OAuthClient).where(OAuthClient.client_id == client_id))


def authenticate_client(session: Session, client_id: str | None, client_secret: str | None) -> OAuthClient:
    client = get_client(session, client_id)
    if client is None:
        raise OAuthError("invalid_client", "cliente desconhecido", 401)
    if client.client_secret_hash:
        if not client_secret or not safe_equals(sha256_hex(client_secret), client.client_secret_hash):
            raise OAuthError("invalid_client", "autenticação do cliente falhou", 401)
    return client


# ------------------------------------------------------------- autorização
@dataclass
class AuthorizeRequest:
    client: OAuthClient
    redirect_uri: str
    state: str
    code_challenge: str
    scope: str
    resource: str


def validate_authorize_client(session: Session, params: dict[str, str]) -> tuple[OAuthClient, str]:
    """Primeira etapa: cliente e redirect_uri. Erros aqui NÃO podem redirecionar."""
    client = get_client(session, params.get("client_id"))
    if client is None:
        raise OAuthError("invalid_client", "Cliente OAuth desconhecido. Remova e adicione o conector de novo.")
    redirect_uri = params.get("redirect_uri") or ""
    if not redirect_uri:
        if len(client.redirect_uris) != 1:
            raise OAuthError("invalid_request", "redirect_uri obrigatório")
        redirect_uri = client.redirect_uris[0]
    if redirect_uri not in client.redirect_uris:
        raise OAuthError("invalid_request", "redirect_uri não registrado para este cliente")
    return client, redirect_uri


def validate_authorize_params(client: OAuthClient, redirect_uri: str, params: dict[str, str],
                              allowed_resources: set[str], default_resource: str) -> AuthorizeRequest:
    """Segunda etapa: erros aqui voltam para o redirect_uri com ?error=."""
    if params.get("response_type") != "code":
        raise OAuthError("unsupported_response_type", "response_type deve ser 'code'")
    challenge = params.get("code_challenge") or ""
    if not _CHALLENGE_RE.match(challenge):
        raise OAuthError("invalid_request", "PKCE obrigatório: code_challenge ausente ou inválido")
    if (params.get("code_challenge_method") or "") != "S256":
        raise OAuthError("invalid_request", "PKCE: code_challenge_method deve ser S256")
    resource = (params.get("resource") or "").rstrip("/") or default_resource
    if resource not in allowed_resources:
        raise OAuthError("invalid_target", f"recurso desconhecido: {resource}")
    return AuthorizeRequest(
        client=client,
        redirect_uri=redirect_uri,
        state=params.get("state") or "",
        code_challenge=challenge,
        scope=SCOPE,
        resource=resource,
    )


def create_code(session: Session, req: AuthorizeRequest, user: User) -> str:
    code = new_token("obs_code_", 32)
    session.add(
        OAuthAuthCode(
            code_hash=sha256_hex(code),
            client_id=req.client.client_id,
            user_id=user.id,
            redirect_uri=req.redirect_uri,
            code_challenge=req.code_challenge,
            scope=req.scope,
            resource=req.resource,
            expires_at=now_utc() + CODE_TTL,
        )
    )
    session.flush()
    return code


def _pkce_ok(verifier: str, challenge: str) -> bool:
    if not _VERIFIER_RE.match(verifier or ""):
        return False
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return safe_equals(computed, challenge)


def _issue(session: Session, client: OAuthClient, *, user_id: int, scope: str, resource: str,
           family_id: str) -> dict[str, Any]:
    access = new_token(OAUTH_ACCESS_PREFIX, 32)
    refresh = new_token(OAUTH_REFRESH_PREFIX, 32)
    now = client.last_used_at = now_utc()
    session.add(
        OAuthToken(
            family_id=family_id,
            client_id=client.client_id,
            user_id=user_id,
            access_hash=sha256_hex(access),
            refresh_hash=sha256_hex(refresh),
            scope=scope,
            resource=resource,
            access_expires_at=now + ACCESS_TTL,
            refresh_expires_at=now + REFRESH_TTL,
        )
    )
    session.flush()
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": int(ACCESS_TTL.total_seconds()),
        "refresh_token": refresh,
        "scope": scope,
    }


def _revoke_family(session: Session, family_id: str) -> None:
    now = now_utc()
    for row in session.scalars(select(OAuthToken).where(OAuthToken.family_id == family_id)):
        if row.revoked_at is None:
            row.revoked_at = now


def exchange_code(session: Session, client: OAuthClient, form: dict[str, str]) -> dict[str, Any]:
    code = form.get("code") or ""
    row = session.scalar(select(OAuthAuthCode).where(OAuthAuthCode.code_hash == sha256_hex(code)))
    if row is None or row.client_id != client.client_id:
        raise OAuthError("invalid_grant", "código inválido")
    family_id = row.code_hash[:40]
    if row.used_at is not None:
        _revoke_family(session, family_id)  # reuso de código: invalida o que foi emitido com ele
        raise OAuthError("invalid_grant", "código já utilizado")
    row.used_at = now_utc()
    if row.expires_at <= now_utc():
        raise OAuthError("invalid_grant", "código expirado")
    redirect_uri = form.get("redirect_uri")
    if redirect_uri and redirect_uri != row.redirect_uri:
        raise OAuthError("invalid_grant", "redirect_uri diferente do usado na autorização")
    if not _pkce_ok(form.get("code_verifier") or "", row.code_challenge):
        raise OAuthError("invalid_grant", "PKCE: code_verifier inválido")
    resource = (form.get("resource") or "").rstrip("/")
    if resource and resource != row.resource:
        raise OAuthError("invalid_target", "resource diferente do autorizado")
    user = session.get(User, row.user_id)
    if user is None or not user.active:
        raise OAuthError("invalid_grant", "usuário inativo")
    return _issue(session, client, user_id=user.id, scope=row.scope, resource=row.resource, family_id=family_id)


def refresh(session: Session, client: OAuthClient, form: dict[str, str]) -> dict[str, Any]:
    raw = form.get("refresh_token") or ""
    row = session.scalar(select(OAuthToken).where(OAuthToken.refresh_hash == sha256_hex(raw)))
    if row is None or row.client_id != client.client_id:
        raise OAuthError("invalid_grant", "refresh token inválido")
    if row.refresh_used_at is not None:
        _revoke_family(session, row.family_id)
        raise OAuthError("invalid_grant", "refresh token já utilizado (sessão revogada por segurança)")
    now = now_utc()
    if row.revoked_at is not None or (row.refresh_expires_at and row.refresh_expires_at <= now):
        raise OAuthError("invalid_grant", "refresh token expirado ou revogado")
    resource = (form.get("resource") or "").rstrip("/")
    if resource and resource != row.resource:
        raise OAuthError("invalid_target", "resource diferente do autorizado")
    user = session.get(User, row.user_id)
    if user is None or not user.active:
        raise OAuthError("invalid_grant", "usuário inativo")
    row.refresh_used_at = now
    row.revoked_at = now
    return _issue(session, client, user_id=user.id, scope=row.scope, resource=row.resource, family_id=row.family_id)


def revoke(session: Session, client: OAuthClient | None, token: str) -> None:
    digest = sha256_hex(token or "")
    row = session.scalar(select(OAuthToken).where(OAuthToken.access_hash == digest))
    is_refresh = False
    if row is None:
        row = session.scalar(select(OAuthToken).where(OAuthToken.refresh_hash == digest))
        is_refresh = row is not None
    if row is None:
        return
    if client is not None and row.client_id != client.client_id:
        return
    if is_refresh:
        _revoke_family(session, row.family_id)
    elif row.revoked_at is None:
        row.revoked_at = now_utc()


def revoke_client(session: Session, client_id: str) -> None:
    now = now_utc()
    for row in session.scalars(select(OAuthToken).where(OAuthToken.client_id == client_id)):
        if row.revoked_at is None:
            row.revoked_at = now
    client = get_client(session, client_id)
    if client is not None:
        session.delete(client)


def revoke_user_grants(session: Session, user_id: int, client_id: str) -> int:
    return session.query(OAuthToken).filter(
        OAuthToken.user_id == user_id, OAuthToken.client_id == client_id, OAuthToken.revoked_at.is_(None),
    ).update({OAuthToken.revoked_at: now_utc()})


def purge_expired(session: Session) -> None:
    now = now_utc()
    session.query(OAuthAuthCode).filter(OAuthAuthCode.expires_at < now - timedelta(days=1)).delete()
    session.query(OAuthToken).filter(
        OAuthToken.refresh_expires_at < now - timedelta(days=7)
    ).delete()


def server_metadata(issuer: str) -> dict[str, Any]:
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/oauth/authorize",
        "token_endpoint": f"{issuer}/oauth/token",
        "registration_endpoint": f"{issuer}/oauth/register",
        "revocation_endpoint": f"{issuer}/oauth/revoke",
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": list(SUPPORTED_AUTH_METHODS),
        "revocation_endpoint_auth_methods_supported": list(SUPPORTED_AUTH_METHODS),
        "scopes_supported": [SCOPE],
        "authorization_response_iss_parameter_supported": True,
        "service_documentation": f"{issuer}/",
    }


def resource_metadata(resource: str, issuer: str) -> dict[str, Any]:
    return {
        "resource": resource,
        "authorization_servers": [issuer],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
        "resource_name": "OBS — Rádio 93 FM",
    }
