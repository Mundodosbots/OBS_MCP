"""Exibições, usuários, tokens e auditoria."""

from __future__ import annotations

import csv
import io
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import Select, func, or_, select
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData

from app import ops
from app.audit import log as audit
from app.auth import sessions, tokens, users
from app.auth.oauth import service as oauth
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
from app.db.models import AuditLog, OAuthClient, OAuthToken, PersonalToken, User
from app.db.session import db_session
from app.sponsors import service as sponsors
from app.timeutil import now_local, now_utc
from app.urls import mcp_resource
from app.web.actions import run_action
from app.web.deps import EXPIRED, is_https, not_found, number, redirect, render, require, verify_csrf

router = APIRouter()

HISTORY, USERS, TOKENS = require("auditoria"), require("usuarios"), require("tokens_proprios")
ROLES = (ROLE_OPERATOR, ROLE_ADMIN, ROLE_SUPERADMIN)
NEW_TOKEN_COOKIE = "obs_novo_token"
HISTORY_ROWS, AUDIT_PAGE = 1000, 100
MAX_TOKEN_DAYS = 3650


# ---------------------------------------------------------------- exibições
def _day(value: str | None, default: date) -> date:
    try:
        return date.fromisoformat(value) if value else default
    except ValueError:
        return default


def _filters(request: Request) -> dict[str, Any]:
    q, today = request.query_params, now_local().date()
    return {
        "start": _day(q.get("inicio"), today - timedelta(days=6)), "end": _day(q.get("fim"), today),
        "sponsor_id": number(q.get("patrocinador")),
        "kind": q["tipo"] if q.get("tipo") in ("noticia", "patrocinador") else None,
    }


@router.get("/exibicoes")
async def history_page(request: Request, _p: Principal = Depends(HISTORY)) -> Response:
    chosen = _filters(request)
    rows, totals = await run_in_threadpool(ops.display_history, **chosen, limit=HISTORY_ROWS)
    return render(request, "exibicoes.html", rows=rows, filtro=chosen, patrocinadores=sponsors.list_sponsors(),
                  resumo=totals, total=sum(totals.values()), query=str(request.url.query))


def _cell(value: Any) -> str:
    """O Excel executaria como fórmula um texto que começa com um destes sinais."""
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


@router.get("/exibicoes.csv")
async def history_csv(request: Request, _p: Principal = Depends(HISTORY)) -> Response:
    chosen = _filters(request)
    name = f"exibicoes_{chosen['start']}_{chosen['end']}.csv"
    return Response(await run_in_threadpool(_spreadsheet, chosen), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _spreadsheet(chosen: dict[str, Any]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    columns = ("inicio", "fim", "tipo", "origem", "item", "patrocinador", "programa", "resultado", "motivo")
    writer.writerow([*columns, "duracao_s"])
    rows, _totals = ops.display_history(**chosen)
    for row in reversed(rows):
        seconds = "" if row["duracao_s"] is None else f"{row['duracao_s']:.1f}".replace(".", ",")
        writer.writerow([*(_cell(row[column]) for column in columns), seconds])
    return buffer.getvalue().encode("utf-8-sig")  # BOM: o Excel abre com os acentos certos


# ----------------------------------------------------------------- usuários
def _permissions(form: FormData) -> list[str]:
    return [p for p in form.getlist("permissoes") if p in ALL_PERMISSIONS]


@router.get("/usuarios")
async def users_page(request: Request, principal: Principal = Depends(USERS)) -> Response:
    with db_session() as session:
        rows = list(session.scalars(select(User).order_by(User.role, User.username)))
    return render(request, "usuarios.html", usuarios=rows, pode_gerenciar=lambda role: can_manage(principal, role),
                  permitidas=sorted(grantable(principal)), papeis_criaveis=[r for r in ROLES if can_manage(principal, r)])


@router.post("/usuarios/novo")
async def user_create(request: Request, principal: Principal = Depends(USERS)) -> Response:
    form = await request.form()

    def create() -> str:
        with db_session() as session:
            user = users.create_user(
                session, actor=principal, username=str(form.get("usuario", "")), password=str(form.get("senha", "")),
                role=str(form.get("papel", ROLE_OPERATOR)), permissions=_permissions(form),
                display_name=str(form.get("nome", "")))
            return f"Usuário '{user.username}' criado."

    return await run_action(request, principal, "criar_usuario", lambda _d: run_in_threadpool(create), back="/usuarios",
                            form=form, audit_args={"usuario": form.get("usuario"), "papel": form.get("papel"),
                                                   "permissoes": _permissions(form)})


@router.get("/usuarios/{user_id}")
async def user_edit_page(user_id: int, request: Request, principal: Principal = Depends(USERS)) -> Response:
    with db_session() as session:
        user = session.get(User, user_id)
    if user is None:
        return not_found(request, "Usuário não encontrado.")
    if not can_manage(principal, user.role) and user.id != principal.user_id:
        return render(request, "erro.html", status_code=403, titulo="Sem permissão",
                      mensagem="Você não pode editar esse usuário.")
    return render(request, "usuario_form.html", u=user, permitidas=sorted(grantable(principal)),
                  efetivas=sorted(permissions_for(user.role, user.permissions)),
                  papeis_possiveis=[r for r in ROLES if can_manage(principal, r)])


@router.post("/usuarios/{user_id}")
async def user_update(user_id: int, request: Request, principal: Principal = Depends(USERS)) -> Response:
    form = await request.form()

    def update() -> str:
        with db_session() as session:
            user = session.get(User, user_id)
            if user is None:
                raise ops.OpError("Usuário não encontrado.")
            changes: dict[str, Any] = {}
            if user.id != principal.user_id:  # papel, permissões e acesso próprios ninguém muda
                # as permissões que quem edita não pode dar nem tirar não aparecem no formulário: ficam como estão
                kept = set(user.permissions or []) - grantable(principal)
                changes = {"role": str(form.get("papel") or user.role), "active": form.get("ativo") == "1",
                           "permissions": sorted(kept.union(_permissions(form)))}
            password = str(form.get("nova_senha", "")) or None
            users.update_user(session, actor=principal, user=user, display_name=str(form.get("nome", user.display_name)),
                              new_password=password, **changes)
            if password or not user.active:  # quem entrou com a senha antiga cai; a sessão de quem está trocando, não
                own = request.cookies.get(sessions.COOKIE_NAME) if user.id == principal.user_id else None
                sessions.destroy_user_sessions(session, user.id, keep=own)
            return f"Usuário '{user.username}' salvo."

    return await run_action(request, principal, "editar_usuario", lambda _d: run_in_threadpool(update),
                            back=f"/usuarios/{user_id}", form=form, audit_args={
                                "id": user_id, "papel": form.get("papel"), "ativo": form.get("ativo") == "1",
                                "permissoes": _permissions(form), "trocou_acesso": bool(form.get("nova_senha"))})


# ------------------------------------------------------------------- tokens
def _visible_tokens(principal: Principal) -> Select:
    query = select(PersonalToken, User).join(User, User.id == PersonalToken.user_id)
    if principal.role == ROLE_SUPERADMIN:
        return query
    if principal.role == ROLE_ADMIN:
        return query.where(or_(User.role == ROLE_OPERATOR, User.id == principal.user_id))
    return query.where(User.id == principal.user_id)


@router.get("/tokens")
async def tokens_page(request: Request, principal: Principal = Depends(TOKENS)) -> Response:
    connections = (
        select(OAuthToken.client_id, User.username, func.max(OAuthToken.last_used_at))
        .join(User, User.id == OAuthToken.user_id)
        .where(OAuthToken.revoked_at.is_(None), OAuthToken.refresh_expires_at > now_utc())
        .group_by(OAuthToken.client_id, User.username)
    )
    if principal.role != ROLE_SUPERADMIN:
        connections = connections.where(OAuthToken.user_id == principal.user_id)
    with db_session() as session:
        rows = list(session.execute(_visible_tokens(principal).order_by(PersonalToken.created_at.desc())))
        connected = list(session.execute(connections))
        clients = {c.client_id: c.client_name or c.client_id for c in session.scalars(select(OAuthClient))}
    created = request.cookies.get(NEW_TOKEN_COOKIE)
    response = render(request, "tokens.html", tokens=rows, conexoes=connected, clientes=clients, novo_token=created,
                      permitidas=sorted(principal.permissions), mcp_url=mcp_resource(request), agora=now_utc())
    if created:
        response.delete_cookie(NEW_TOKEN_COOKIE, path="/tokens")
    return response


@router.post("/tokens/novo")
async def token_create(request: Request, principal: Principal = Depends(TOKENS)) -> Response:
    form = await request.form()
    if not verify_csrf(request, form):
        return redirect("/tokens", erro=EXPIRED)
    text = str(form.get("validade_dias", "")).strip()
    days = number(text)
    if text and not (days and days <= MAX_TOKEN_DAYS):
        return redirect("/tokens", erro=f"A validade é um número de 1 a {MAX_TOKEN_DAYS} dias, ou em branco.")
    chosen = _permissions(form) if form.get("restringir") == "1" else None
    if chosen == []:
        return redirect("/tokens", erro="Marque pelo menos uma permissão, ou não restrinja.")

    def create() -> str:
        with db_session() as session:
            raw, _token = tokens.create_personal_token(
                session, user=session.get(User, principal.user_id), name=str(form.get("nome", "")), permissions=chosen,
                expires_at=now_utc() + timedelta(days=days) if days else None)
            return raw

    try:
        raw = await run_in_threadpool(create)
    except tokens.TokenError as exc:
        return redirect("/tokens", erro=str(exc))
    audit.record(source="painel", action="criar_token", result="ok", principal=principal,
                 args={"nome": form.get("nome"), "permissoes": chosen, "validade_dias": days})
    response = redirect("/tokens", ok="Token criado. Copie agora: ele não será mostrado de novo.")
    # O token passa por um cookie de um minuto, que só vai para /tokens e é apagado quando a página o mostra.
    response.set_cookie(NEW_TOKEN_COOKIE, raw, max_age=60, httponly=True, samesite="strict", path="/tokens",
                        secure=is_https(request))
    return response


@router.post("/tokens/oauth/revogar")
async def connection_revoke(request: Request, principal: Principal = Depends(TOKENS)) -> Response:
    def work(d: dict[str, str]) -> str:
        username = d.get("usuario", principal.username)
        if username != principal.username and principal.role != ROLE_SUPERADMIN:
            raise ops.OpError("Só um superadmin desconecta outra pessoa.")
        with db_session() as session:
            owner = session.scalar(select(User).where(User.username == username))
            if owner is None:
                raise ops.OpError("Usuário não encontrado.")
            if not oauth.revoke_user_grants(session, owner.id, d.get("client_id", "")):
                raise ops.OpError("Essa conexão já não estava ativa.")
        return f"Conexão de '{username}' desfeita. Para voltar, é preciso autorizar de novo."

    return await run_action(request, principal, "revogar_conexao_oauth", work, back="/tokens")


@router.post("/tokens/{token_id}/revogar")
async def token_revoke(token_id: int, request: Request, principal: Principal = Depends(TOKENS)) -> Response:
    def work(_d: dict[str, str]) -> str:
        with db_session() as session:
            row = session.execute(_visible_tokens(principal).where(PersonalToken.id == token_id)).first()
            if row is None:
                raise ops.OpError("Token não encontrado.")
            tokens.revoke_personal_token(session, row[0])
            return f"Token '{row[0].name}' revogado."

    return await run_action(request, principal, "revogar_token", work, back="/tokens", audit_args={"id": token_id})


# ---------------------------------------------------------------- auditoria
@router.get("/auditoria")
async def audit_page(request: Request, _p: Principal = Depends(HISTORY)) -> Response:
    q = {name: value.strip() for name, value in request.query_params.items() if value.strip()}
    page = number(q.get("pagina")) or 1
    query = select(AuditLog).order_by(AuditLog.id.desc())
    for name, column in (("origem", AuditLog.source), ("resultado", AuditLog.result)):
        if name in q:
            query = query.where(column == q[name])
    if "usuario" in q:
        query = query.where(AuditLog.username == q["usuario"].lower())
    if "acao" in q:
        query = query.where(AuditLog.action.contains(q["acao"], autoescape=True))
    with db_session() as session:
        rows = list(session.scalars(query.offset((page - 1) * AUDIT_PAGE).limit(AUDIT_PAGE + 1)))
    return render(request, "auditoria.html", rows=rows[:AUDIT_PAGE], tem_mais=len(rows) > AUDIT_PAGE, pagina=page, filtros=q)
