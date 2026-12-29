"""Endereços que atendem quem ainda não entrou (login, conexão do Claude, links): nada do que chega por ali pode dar erro
interno, encher a memória ou impedir a rádio de conectar."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest

from app import ratelimit
from app.auth.oauth import service as oauth
from app.db.models import OAuthClient
from app.db.session import db_session
from app.timeutil import now_utc
from tests.conftest import login, make_user
from tests.test_oauth import REDIRECT, connect, register


def routes_of(router) -> list:
    """Todas as rotas, na ordem em que o servidor procura."""
    found = []
    for route in router.routes:
        included = getattr(route, "original_router", None)
        found += routes_of(included) if included else [route] if getattr(route, "methods", None) else []
    return found


def test_so_estes_enderecos_abrem_sem_login(app_client):
    opened = set()
    for route in routes_of(app_client.app.router):
        for method in route.methods - {"HEAD"}:
            response = app_client.request(method, re.sub(r"\{\w+\}", "7", route.path), follow_redirects=False)
            assert response.status_code < 500, (method, route.path)
            if not response.headers.get("location", "").startswith("/login"):
                opened.add(route.path)
    assert {path for path in opened if not path.startswith("/.well-known/")} == {
        "/login", "/saude", "/robots.txt", "/favicon.ico", "/enviar/{code}", "/ver-arte/{code}", "/musica/{code}",
        "/oauth/register", "/oauth/authorize", "/oauth/token", "/oauth/revoke", "/mcp", "/mcp/"}
    assert app_client.post("/mcp").status_code == 401


@pytest.mark.parametrize("metadata", [
    {"redirect_uris": ["http://[::1"]},
    {"redirect_uris": [REDIRECT], "grant_types": [["authorization_code"]]},
    {"redirect_uris": [REDIRECT], "grant_types": [{}]},
    {"redirect_uris": [REDIRECT], "token_endpoint_auth_method": ["none"]},
    {"redirect_uris": [REDIRECT], "response_types": {"code": 1}},
    ["não é um objeto"],
])
def test_registro_estranho_e_recusado(app_client, metadata):
    response = app_client.post("/oauth/register", json=metadata)
    assert response.status_code == 400 and response.json()["error"].startswith("invalid_")


def test_registro_com_json_sem_fim_e_recusado(app_client):
    response = app_client.post("/oauth/register", content="[" * 200_000, headers={"Content-Type": "application/json"})
    assert response.status_code == 400


def test_registros_de_curiosos_nao_impedem_a_conexao(app_client, monkeypatch):
    """O registro é público: com a lista cheia, sai quem se registrou e nunca conectou, e a rádio continua conectando."""
    monkeypatch.setattr(oauth, "MAX_CLIENTS", 4)
    make_user("diretora", "superadmin")
    station = register(app_client)["client_id"]
    connect(app_client, station)
    strangers = [register(app_client)["client_id"] for _ in range(3)]
    # quem se registrou agora ainda pode estar digitando a senha: não perde o lugar
    assert app_client.post("/oauth/register", json={"redirect_uris": [REDIRECT]}).status_code == 400
    # mandar um código inventado não faz o registro contar como usado
    app_client.post("/oauth/token", data={"grant_type": "authorization_code", "code": "x", "client_id": strangers[0],
                                          "code_verifier": "y" * 43})
    with db_session() as session:
        session.query(OAuthClient).update({OAuthClient.created_at: now_utc() - timedelta(hours=1)})
    new = register(app_client)["client_id"]
    with db_session() as session:
        assert {client.client_id for client in session.query(OAuthClient)} == {station, new}


def test_limitador_esquece_quem_foi_embora(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: clock[0])
    limiter = ratelimit.RateLimiter(5, 60)
    for n in range(6000):
        assert limiter.allow(f"ip{n}")
    clock[0] += 61
    for _ in range(5):
        assert limiter.allow("agora")
    assert not limiter.allow("agora")
    assert len(limiter._hits) == 1


@pytest.mark.parametrize("target", ["http://[::1", "//outro.exemplo.test", "%5Coutro.exemplo.test", "/%09/outro.exemplo.test"])
def test_volta_do_login_so_para_paginas_do_painel(app_client, target):
    make_user("diretora", "superadmin")
    page = app_client.get(f"/login?next={target}")
    assert page.status_code == 200 and 'name="next" value="/"' in page.text
    login(app_client, "diretora")
    assert app_client.get(f"/login?next={target}", follow_redirects=False).headers["location"] == "/"


@pytest.mark.parametrize("code", ["9" * 5000 + "-1-x", "1-" + "9" * 5000 + "-x", "1-²-x", "--", "a"])
def test_link_de_arte_estranho(app_client, code):
    assert app_client.get(f"/ver-arte/{code}").status_code == 404
