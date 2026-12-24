"""Rotas OAuth 2.1 e metadados (RFC 8414 / RFC 9728) para o conector do Claude."""

from __future__ import annotations

import base64
from typing import Any
from urllib.parse import unquote, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from app.audit import log as audit
from app.auth.oauth import service as oauth
from app.db.models import User
from app.db.session import db_session
from app.ratelimit import RateLimiter
from app.urls import mcp_resource, mcp_resource_candidates, public_base
from app.web.deps import (
    check_pre_csrf,
    client_ip,
    load_principal,
    pre_csrf,
    render,
    set_session_cookie,
    verify_csrf,
)
from app.web.routes.auth import do_login

router = APIRouter()

OAUTH_PARAMS = ("client_id", "redirect_uri", "response_type", "code_challenge", "code_challenge_method", "state",
                "resource", "scope")
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}

_register_limiter = RateLimiter(10, 60)
_token_limiter = RateLimiter(60, 60)


def _json(data: dict[str, Any], status: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers={**NO_STORE, **(headers or {})})


# ---------------------------------------------------------------- metadados
@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
async def protected_resource(request: Request):
    issuer = public_base(request)
    return JSONResponse(oauth.resource_metadata(mcp_resource(request), issuer))


@router.get("/.well-known/oauth-authorization-server")
@router.get("/.well-known/oauth-authorization-server/mcp")
@router.get("/.well-known/openid-configuration")
@router.get("/.well-known/openid-configuration/mcp")
async def authorization_server(request: Request):
    return JSONResponse(oauth.server_metadata(public_base(request)))


# ---------------------------------------------------------------- registro
@router.post("/oauth/register")
async def register(request: Request):
    ip = client_ip(request)
    if not _register_limiter.allow(ip):
        return _json({"error": "slow_down", "error_description": "muitas requisições"}, 429)
    try:
        body = await request.json()
    except (ValueError, RecursionError):  # não é JSON, não é texto ou tem colchetes demais
        return _json({"error": "invalid_client_metadata", "error_description": "corpo JSON inválido"}, 400)

    def _register() -> tuple[int, dict[str, Any]]:
        with db_session() as session:
            try:
                client, secret = oauth.register_client(session, body)
            except oauth.OAuthError as exc:
                return exc.status, exc.to_json()
            return 201, oauth.client_registration_response(client, secret)

    status, data = await run_in_threadpool(_register)
    audit.record(source="sistema", action="oauth_registro_cliente", result="ok" if status == 201 else "erro", ip=ip,
                 args={"client_name": body.get("client_name") if isinstance(body, dict) else None,
                       "client_id": data.get("client_id")},
                 detail=data.get("error_description", ""))
    return _json(data, status)


# ------------------------------------------------------------- autorização
def _with_query(uri: str, params: dict[str, str]) -> str:
    parts = urlsplit(uri)
    extra = urlencode({k: v for k, v in params.items() if v})
    query = f"{parts.query}&{extra}" if parts.query else extra
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _params_from(source: Any) -> dict[str, str]:
    return {k: str(source.get(k, ""))[:2000] for k in OAUTH_PARAMS if source.get(k) is not None}


class _Validated:
    def __init__(self, client_name: str, client_id: str, redirect_uri: str, req: oauth.AuthorizeRequest | None,
                 error: oauth.OAuthError | None, fatal: bool) -> None:
        self.client_name = client_name
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.req = req
        self.error = error
        self.fatal = fatal  # erro antes de validar redirect_uri: não pode redirecionar


def _validate(request: Request, params: dict[str, str]) -> _Validated:
    allowed = mcp_resource_candidates(request)
    default = mcp_resource(request)
    with db_session() as session:
        try:
            client, redirect_uri = oauth.validate_authorize_client(session, params)
        except oauth.OAuthError as exc:
            return _Validated("", "", "", None, exc, True)
        name = client.client_name or client.client_id
        try:
            req = oauth.validate_authorize_params(client, redirect_uri, params, allowed, default)
        except oauth.OAuthError as exc:
            return _Validated(name, client.client_id, redirect_uri, None, exc, False)
        return _Validated(name, client.client_id, redirect_uri, req, None, False)


def _error_redirect(request: Request, v: _Validated, error: str, description: str, state: str) -> RedirectResponse:
    target = _with_query(v.redirect_uri, {"error": error, "error_description": description, "state": state,
                                          "iss": public_base(request)})
    return RedirectResponse(target, status_code=302)


def _fatal_page(request: Request, exc: oauth.OAuthError):  # noqa: ANN202
    return render(request, "erro.html", status_code=400, titulo="Não foi possível autorizar",
                  mensagem=f"{exc.description} ({exc.error})")


def _login_page(request: Request, v: _Validated, params: dict[str, str], message: str = "", status: int = 200,
                username: str = ""):  # noqa: ANN202
    return render(
        request, "login.html", status_code=status, pre_csrf=pre_csrf(request), next_url="/",
        action="/oauth/authorize", extra=params, mensagem=message, usuario=username,
        aviso=f"Entre para autorizar o conector '{v.client_name}' a controlar o OBS da rádio.",
    )


def _redirect_host(uri: str) -> str:
    return urlsplit(uri).netloc or uri


@router.get("/oauth/authorize")
async def authorize(request: Request):
    params = _params_from(request.query_params)
    v = await run_in_threadpool(_validate, request, params)
    if v.fatal:
        return _fatal_page(request, v.error)
    if v.error is not None:
        return _error_redirect(request, v, v.error.error, v.error.description, params.get("state", ""))
    principal = await load_principal(request)
    if principal is None:
        return _login_page(request, v, params)
    return render(request, "oauth_consent.html", cliente=v.client_name, destino=_redirect_host(v.redirect_uri),
                  params=params, permissoes=sorted(principal.permissions))


@router.post("/oauth/authorize")
async def authorize_submit(request: Request):
    form = await request.form()
    params = _params_from(form)
    v = await run_in_threadpool(_validate, request, params)
    if v.fatal:
        return _fatal_page(request, v.error)
    state = params.get("state", "")
    if v.error is not None:
        return _error_redirect(request, v, v.error.error, v.error.description, state)

    # Etapa 1: login (usuário e senha)
    if "usuario" in form:
        if not check_pre_csrf(request, form):
            return _login_page(request, v, params, "Formulário expirado. Tente de novo.", 400)
        raw, error = await do_login(request, form)
        if raw is None:
            return _login_page(request, v, params, error, 401, str(form.get("usuario", ""))[:64])
        response = RedirectResponse("/oauth/authorize?" + urlencode(params), status_code=303)
        set_session_cookie(response, raw, request)
        return response

    # Etapa 2: consentimento
    principal = await load_principal(request)
    if principal is None:
        return _login_page(request, v, params, "Sua sessão expirou. Entre de novo.")
    if not verify_csrf(request, form):
        return render(request, "erro.html", status_code=400, titulo="Formulário expirado",
                      mensagem="Volte ao Claude e tente conectar de novo.")
    ip = client_ip(request)
    if form.get("decisao") != "permitir":
        audit.record(source="sistema", action="oauth_autorizacao", result="negado", principal=principal, ip=ip,
                     args={"client_id": v.client_id})
        return _error_redirect(request, v, "access_denied", "o usuário negou o acesso", state)
    if not principal.permissions:
        return render(request, "erro.html", status_code=403, titulo="Sem permissões",
                      mensagem="Seu usuário não tem nenhuma permissão. Fale com o administrador.")

    def _code() -> str:
        with db_session() as session:
            user = session.get(User, principal.user_id)
            client = oauth.get_client(session, v.client_id)
            if user is None or not user.active or client is None:
                raise oauth.OAuthError("access_denied", "usuário ou cliente indisponível")
            req = v.req
            req.client = client
            return oauth.create_code(session, req, user)

    try:
        code = await run_in_threadpool(_code)
    except oauth.OAuthError as exc:
        return _error_redirect(request, v, exc.error, exc.description, state)
    audit.record(source="sistema", action="oauth_autorizacao", result="ok", principal=principal, ip=ip,
                 args={"client_id": v.client_id, "cliente": v.client_name})
    target = _with_query(v.redirect_uri, {"code": code, "state": state, "iss": public_base(request)})
    return RedirectResponse(target, status_code=302)


# -------------------------------------------------------------------- token
def _client_credentials(request: Request, form: Any) -> tuple[str | None, str | None]:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
            cid, _, secret = decoded.partition(":")
            return unquote(cid), unquote(secret)
        except (ValueError, UnicodeDecodeError):
            return None, None
    cid = form.get("client_id")
    secret = form.get("client_secret")
    return (str(cid) if cid else None), (str(secret) if secret else None)


@router.post("/oauth/token")
async def token(request: Request):
    ip = client_ip(request)
    if not _token_limiter.allow(ip):
        return _json({"error": "slow_down", "error_description": "muitas requisições"}, 429)
    form = await request.form()
    data = {k: str(v) for k, v in form.items() if isinstance(v, str)}
    client_id, client_secret = _client_credentials(request, form)
    grant = data.get("grant_type", "")

    def _run() -> tuple[int, dict[str, Any]]:
        # Erros OAuth são tratados DENTRO da sessão para que marcações (código usado,
        # família revogada por reuso) sejam gravadas mesmo quando a resposta é erro.
        with db_session() as session:
            try:
                client = oauth.authenticate_client(session, client_id, client_secret)
                if grant == "authorization_code":
                    return 200, oauth.exchange_code(session, client, data)
                if grant == "refresh_token":
                    return 200, oauth.refresh(session, client, data)
                raise oauth.OAuthError("unsupported_grant_type", "grant_type suportados: authorization_code, "
                                                                 "refresh_token")
            except oauth.OAuthError as exc:
                return exc.status, exc.to_json()

    status, payload = await run_in_threadpool(_run)
    if status != 200:
        audit.record(source="sistema", action="oauth_token", result="erro", ip=ip,
                     args={"client_id": client_id, "grant_type": grant}, detail=payload.get("error_description", ""))
    headers = {"WWW-Authenticate": "Basic"} if status == 401 else None
    return _json(payload, status, headers)


@router.post("/oauth/revoke")
async def revoke(request: Request):
    form = await request.form()
    raw = str(form.get("token", ""))
    client_id, client_secret = _client_credentials(request, form)

    def _run() -> int:
        with db_session() as session:
            client = None
            if client_id:
                try:
                    client = oauth.authenticate_client(session, client_id, client_secret)
                except oauth.OAuthError:
                    return 401
            oauth.revoke(session, client, raw)
            return 200

    status = await run_in_threadpool(_run)
    if status == 401:
        return _json({"error": "invalid_client", "error_description": "autenticação do cliente falhou"}, 401,
                     {"WWW-Authenticate": "Basic"})
    return Response(status_code=200, headers=NO_STORE)

