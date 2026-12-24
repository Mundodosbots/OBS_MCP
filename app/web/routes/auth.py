"""Login, logout e conta do usuário."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData

from app import ops
from app.audit import log as audit
from app.auth import sessions, users
from app.auth.passwords import verify_password
from app.auth.permissions import Principal
from app.auth.secrets_util import sha256_hex
from app.config import get_settings
from app.db.models import User, WebSession
from app.db.session import db_session
from app.ratelimit import RateLimiter
from app.web.actions import run_action
from app.web.deps import (
    EXPIRED,
    check_pre_csrf,
    client_ip,
    first_allowed_page,
    load_principal,
    pre_csrf,
    render,
    require,
    set_session_cookie,
    verify_csrf,
)

router = APIRouter()
_login_limiter = RateLimiter(get_settings().login_rate_per_minute, 60)


def safe_next(value: str) -> str:
    """Só aceita caminhos daqui: um link de login montado por outra pessoa não pode terminar em outro site."""
    if not value.startswith("/") or value.startswith("//") or not value.isprintable() or "\\" in value:
        return "/"  # os navegadores leem "\\" como "/" e ignoram quebras de linha no meio do endereço
    return value


@router.get("/login")
async def login_page(request: Request, next: str = "/") -> Response:  # noqa: A002
    if await load_principal(request) is not None:
        return RedirectResponse(safe_next(next), status_code=303)
    return render(request, "login.html", pre_csrf=pre_csrf(request), next_url=safe_next(next))


async def do_login(request: Request, form: FormData) -> tuple[str | None, str]:
    """Valida usuário/senha. Devolve (cookie_da_sessao, mensagem_de_erro)."""
    ip = client_ip(request)
    if not _login_limiter.allow(ip):
        return None, "Muitas tentativas. Aguarde um minuto."
    username = str(form.get("usuario", ""))[:64]
    password = str(form.get("senha", ""))[:256]
    user_agent = request.headers.get("user-agent", "")

    def _auth() -> tuple[str | None, str]:
        with db_session() as session:
            result = users.authenticate(session, username, password, ip)
            if result.user is None:
                return None, result.error
            raw, _web = sessions.create_session(session, result.user, ip=ip, user_agent=user_agent)
            return raw, ""

    raw, error = await run_in_threadpool(_auth)
    audit.record(source="painel", action="login", result="ok" if raw else "erro", ip=ip,
                 args={"usuario": username}, detail=error)
    return raw, error


@router.post("/login")
async def login_submit(request: Request) -> Response:
    form = await request.form()
    next_url = safe_next(str(form.get("next", "/")))
    if not check_pre_csrf(request, form):
        return render(request, "login.html", status_code=400, pre_csrf=pre_csrf(request), next_url=next_url,
                      mensagem=EXPIRED, usuario=form.get("usuario", ""))
    raw, error = await do_login(request, form)
    if raw is None:
        return render(request, "login.html", status_code=401, pre_csrf=pre_csrf(request), next_url=next_url,
                      mensagem=error, usuario=form.get("usuario", ""))
    if next_url == "/":
        next_url = "/painel/primeira-pagina"
    response = RedirectResponse(next_url, status_code=303)
    set_session_cookie(response, raw, request)
    return response


@router.post("/sair")
async def logout(request: Request) -> Response:
    form = await request.form()
    await load_principal(request)
    if verify_csrf(request, form):
        raw = request.cookies.get(sessions.COOKIE_NAME)

        def _destroy() -> None:
            with db_session() as session:
                sessions.destroy_session(session, raw)

        await run_in_threadpool(_destroy)
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(sessions.COOKIE_NAME, path="/")
    return response


@router.get("/painel/primeira-pagina")
async def first_page(request: Request, principal: Principal = Depends(require())) -> Response:
    target = first_allowed_page(principal)
    if target is None:
        return render(request, "erro.html", titulo="Sem permissões",
                      mensagem="Seu usuário não tem nenhuma permissão. Fale com o administrador.")
    return RedirectResponse(target, status_code=303)


@router.get("/conta")
async def account(request: Request, _p: Principal = Depends(require())) -> Response:
    return render(request, "conta.html")


@router.post("/conta/senha")
async def change_password(request: Request, principal: Principal = Depends(require())) -> Response:
    form = await request.form()
    current, new = str(form.get("atual", "")), str(form.get("nova", ""))

    def change() -> str:
        if new != str(form.get("confirmacao", "")):
            raise ops.OpError("As duas senhas novas não são iguais.")
        with db_session() as session:
            user = session.get(User, principal.user_id)
            if not verify_password(user.password_hash, current):
                raise ops.OpError("Senha atual incorreta.")
            users.update_user(session, actor=principal, user=user, new_password=new)
            keep = sha256_hex(request.cookies.get(sessions.COOKIE_NAME, ""))
            session.query(WebSession).filter(WebSession.user_id == user.id, WebSession.id != keep).delete()
        return "Senha trocada. Em outros aparelhos, será preciso entrar de novo."

    return await run_action(request, principal, "trocar_senha", lambda _d: run_in_threadpool(change), back="/conta",
                            form=form, audit_args={})
