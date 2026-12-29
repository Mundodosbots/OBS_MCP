"""O que as páginas do painel têm em comum: sessão, permissões, CSRF, envio de arquivos e montagem da página."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.types import Message

from app import __version__
from app.auth import sessions
from app.auth.permissions import PERMISSIONS, ROLE_LABELS, Principal
from app.auth.secrets_util import new_token, safe_equals
from app.auth.users import principal_for_user
from app.db.session import db_session
from app.timeutil import fmt_local

WEB_DIR = Path(__file__).resolve().parent
STATIC_DIR = WEB_DIR / "static"
templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))


def _static_version() -> str:
    """Muda junto com o conteúdo dos arquivos: depois de uma atualização, o navegador baixa os novos."""
    digest = hashlib.sha256()
    for name in ("app.js", "style.css"):
        digest.update((STATIC_DIR / name).read_bytes())
    return digest.hexdigest()[:10]


def _fmt_iso(value: str | None, pattern: str = "%d/%m %H:%M:%S") -> str:
    return fmt_local(datetime.fromisoformat(value), pattern) if value else "—"


templates.env.policies["json.dumps_kwargs"] = {"ensure_ascii": False}  # na auditoria, "São João" com os acentos
templates.env.globals.update(fmt=fmt_local, fmt_iso=_fmt_iso, versao=__version__, static_v=_static_version(),
                             PERMISSOES=PERMISSIONS, PAPEIS=ROLE_LABELS)

PRE_CSRF_COOKIE = "obs_csrf"
FLASH_COOKIE = "obs_aviso"
FLASH_MAX = 1000  # letras: um cookie não passa de 4 KB
EXPIRED = "Formulário expirado. Tente de novo."

NAV = [
    ("/", "Início", ("ver_estado",)),
    ("/controle", "Controle", ("cortar_cameras", "cenas_fontes", "transmissao", "gravacao", "audio")),
    ("/telas", "Telas e programas", ("telas", "programas")),
    ("/gc", "GC", ("gc",)),
    ("/noticias", "Notícias", ("noticias",)),
    ("/patrocinadores", "Patrocinadores", ("patrocinadores",)),
    ("/artes", "Artes", ("patrocinadores",)),
    ("/automacao", "Automação", ("automacao_config",)),
    ("/exibicoes", "Exibições", ("auditoria",)),
    ("/usuarios", "Usuários", ("usuarios",)),
    ("/tokens", "Tokens", ("tokens_proprios",)),
    ("/auditoria", "Auditoria", ("auditoria",)),
    ("/sistema", "Sistema", ("sistema",)),
]


class LoginRequired(Exception):
    def __init__(self, next_url: str = "/") -> None:
        self.next_url = next_url


class Forbidden(Exception):
    def __init__(self, permission: str) -> None:
        self.permission = permission


# ------------------------------------------------------------------ quem é
def client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


def is_https(request: Request) -> bool:
    return request.url.scheme == "https"


async def load_principal(request: Request) -> Principal | None:
    if hasattr(request.state, "principal"):
        return request.state.principal
    raw = request.cookies.get(sessions.COOKIE_NAME)
    principal = None
    csrf = ""
    if raw:
        ip = client_ip(request)

        def _load() -> tuple[Principal | None, str]:
            with db_session() as session:
                loaded = sessions.load_session(session, raw)
                if loaded is None:
                    return None, ""
                web, user = loaded
                return principal_for_user(user, kind="sessao", credential_id=web.id[:12], ip=ip), web.csrf_token

        principal, csrf = await run_in_threadpool(_load)
    request.state.principal = principal
    request.state.csrf = csrf
    return principal


def require(*permissions: str) -> Callable[[Request], Awaitable[Principal]]:
    """Dependência: exige login e, se informado, pelo menos uma das permissões."""

    async def dependency(request: Request) -> Principal:
        principal = await load_principal(request)
        if principal is None:
            if request.method != "GET":  # botão clicado com a sessão vencida: o endereço dele não é uma página
                raise LoginRequired
            raise LoginRequired(request.url.path + (f"?{request.url.query}" if request.url.query else ""))
        if permissions and not any(principal.has(p) for p in permissions):
            raise Forbidden(permissions[0])
        return principal

    return dependency


def number(text: str | None) -> int | None:
    """Número que veio do endereço da página ou de um formulário. O que não for um número normal conta como vazio."""
    text = (text or "").strip()
    return int(text) if text.isdecimal() and len(text) < 10 else None


def first_allowed_page(principal: Principal) -> str | None:
    return next((href for href, _label, permissions in NAV if any(principal.has(p) for p in permissions)), None)


# -------------------------------------------------------------- formulários
def verify_csrf(request: Request, form: FormData) -> bool:
    expected, received = getattr(request.state, "csrf", ""), str(form.get("csrf", ""))
    return bool(expected) and safe_equals(expected, received)


def pre_csrf(request: Request) -> str:
    """Token CSRF para formulários sem sessão (login), no padrão double-submit."""
    existing = request.cookies.get(PRE_CSRF_COOKIE)
    if existing and 20 <= len(existing) <= 100:
        return existing
    if not hasattr(request.state, "new_pre_csrf"):
        request.state.new_pre_csrf = new_token(nbytes=24)
    return request.state.new_pre_csrf


def check_pre_csrf(request: Request, form: FormData) -> bool:
    cookie = request.cookies.get(PRE_CSRF_COOKIE, "")
    return bool(cookie) and safe_equals(cookie, str(form.get("csrf", "")))


UPLOAD_ROUTE = 4 * 1024 ** 3  # teto das rotas que recebem arquivos: quem confere o tamanho certo é o `read_upload`


class BadUpload(ValueError):
    """Envio recusado, com mensagem amigável."""


async def read_upload(request: Request, *, max_bytes: int, max_files: int) -> FormData:
    """Lê um formulário com arquivos contando os bytes que chegam (o Content-Length pode faltar ou mentir). Os arquivos
    grandes ficam no disco, não na memória."""
    limit = max_bytes + 1024 * 1024  # folga para os cabeçalhos do formulário
    too_large = BadUpload(f"Arquivo grande demais (máximo {max_bytes // (1024 * 1024)} MB por envio).")
    received = 0

    async def receive() -> Message:
        nonlocal received
        message = await request.receive()
        received += len(message.get("body", b""))
        if received > limit:
            raise too_large
        return message

    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > limit:
        raise too_large
    try:
        return await Request(request.scope, receive).form(max_files=max_files, max_fields=20)
    except HTTPException as exc:  # formulário malformado ou com arquivos demais
        raise BadUpload(f"Envio inválido. Mande até {max_files} arquivos por vez.") from exc


# ---------------------------------------------------------------- respostas
def set_session_cookie(response: Response, raw: str, request: Request) -> None:
    response.set_cookie(sessions.COOKIE_NAME, raw, httponly=True, secure=is_https(request), samesite="lax",
                        max_age=sessions.IDLE_HOURS * 3600 * 2, path="/")


def _flash(request: Request) -> dict[str, str]:
    """Aviso deixado pela página anterior. Vai num cookie, e não no endereço: assim um link montado por outra pessoa não
    consegue mostrar um texto qualquer dentro do painel."""
    try:
        data = json.loads(base64.urlsafe_b64decode(request.cookies.get(FLASH_COOKIE, "")) or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _base(request: Request) -> dict[str, Any]:
    return {"principal": getattr(request.state, "principal", None), "csrf": getattr(request.state, "csrf", "")}


def fragment(request: Request, template: str, **context: Any) -> HTMLResponse:
    """Pedaço de página que o navegador troca sozinho."""
    return templates.TemplateResponse(request, template, {**_base(request), **context},
                                      headers={"Cache-Control": "no-store"})


def render(request: Request, template: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    base, flash = _base(request), _flash(request)
    principal: Principal | None = base["principal"]
    base |= {
        "nav": [(href, label) for href, label, permissions in NAV if any(principal.has(p) for p in permissions)]
        if principal else [],
        "path": request.url.path,
        "ok": flash.get("ok", ""),
        "erro": flash.get("erro", ""),
    }
    response = templates.TemplateResponse(request, template, base | context, status_code=status_code,
                                          headers={"Cache-Control": "no-store"})
    if FLASH_COOKIE in request.cookies:
        response.delete_cookie(FLASH_COOKIE, path="/")
    if value := getattr(request.state, "new_pre_csrf", None):
        response.set_cookie(PRE_CSRF_COOKIE, value, httponly=True, secure=is_https(request), samesite="lax", path="/",
                            max_age=3600 * 12)
    return response


def not_found(request: Request, message: str) -> HTMLResponse:
    return render(request, "erro.html", status_code=404, titulo="Não encontrado", mensagem=message)


def redirect(url: str, *, ok: str = "", erro: str = "") -> RedirectResponse:
    response = RedirectResponse(url, status_code=303)
    if ok or erro:
        text = json.dumps({"ok": ok[:FLASH_MAX], "erro": erro[:FLASH_MAX]}, ensure_ascii=False)
        response.set_cookie(FLASH_COOKIE, base64.urlsafe_b64encode(text.encode()).decode(), max_age=60, httponly=True,
                            samesite="strict", path="/")
    return response


def back_to(request: Request, page: str) -> str:
    """Para onde voltar depois de uma ação que também aparece em "Primeiros passos", no Início."""
    return "/" if request.query_params.get("de") == "inicio" else page


def login_url(next_url: str) -> str:
    return "/login?next=" + quote(next_url, safe="/")
