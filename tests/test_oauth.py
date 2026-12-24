"""OAuth 2.1 do conector do Claude: registro dinâmico, login, consentimento, PKCE, refresh e revogação."""

from __future__ import annotations

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from app.db.models import OAuthToken
from app.db.session import db_session
from tests.conftest import SENHA_TESTE, act, csrf_from, login, make_user
from tests.test_mcp import PENDING, call, rpc, text_of

REDIRECT = "https://claude.ai/api/mcp/auth_callback"
RESOURCE = "http://testserver/mcp"


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def register(client, **extra) -> dict:
    body = {"redirect_uris": [REDIRECT], "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "client_name": "Claude", **extra}
    response = client.post("/oauth/register", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def authorize_params(client_id: str, challenge: str, **extra) -> dict:
    return {"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "code_challenge": challenge,
            "code_challenge_method": "S256", "state": "estado-xyz", "resource": RESOURCE, "scope": "obs", **extra}


def get_code(client, client_id: str, challenge: str, username: str = "diretora") -> str:
    params = authorize_params(client_id, challenge)
    page = client.get("/oauth/authorize?" + urlencode(params))
    assert page.status_code == 200
    assert 'action="/oauth/authorize"' in page.text and "Claude" in page.text
    # etapa 1: login
    response = client.post("/oauth/authorize", data={**params, "usuario": username, "senha": SENHA_TESTE,
                                                     "csrf": csrf_from(page.text)}, follow_redirects=False)
    assert response.status_code == 303
    consent = client.get(response.headers["location"])
    assert "Autorizar acesso" in consent.text
    # etapa 2: consentimento
    response = client.post("/oauth/authorize", data={**params, "csrf": csrf_from(consent.text),
                                                     "decisao": "permitir"}, follow_redirects=False)
    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == REDIRECT
    query = parse_qs(location.query)
    assert query["state"] == ["estado-xyz"]
    assert query["iss"] == ["http://testserver"]
    return query["code"][0]


def exchange(client, client_id: str, code: str, verifier: str):
    return client.post("/oauth/token", data={"grant_type": "authorization_code", "code": code,
                                             "redirect_uri": REDIRECT, "client_id": client_id,
                                             "code_verifier": verifier, "resource": RESOURCE})


def connect(client, client_id: str, username: str = "diretora") -> dict:
    """O caminho inteiro, do login à conexão pronta."""
    client.cookies.clear()
    verifier, challenge = pkce()
    return exchange(client, client_id, get_code(client, client_id, challenge, username), verifier).json()


def mcp_list(client, token: str):
    return rpc(client, token, "tools/list")


def test_metadados(app_client):
    prm = app_client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"] == RESOURCE and prm["authorization_servers"] == ["http://testserver"]
    asm = app_client.get("/.well-known/oauth-authorization-server").json()
    assert asm["code_challenge_methods_supported"] == ["S256"]
    assert asm["registration_endpoint"] == "http://testserver/oauth/register"
    assert "none" in asm["token_endpoint_auth_methods_supported"]


def test_fluxo_completo(app_client):
    make_user("diretora", "superadmin")
    client_id = register(app_client)["client_id"]
    verifier, challenge = pkce()
    code = get_code(app_client, client_id, challenge)

    token_response = exchange(app_client, client_id, code, verifier)
    assert token_response.status_code == 200, token_response.text
    assert token_response.headers["cache-control"] == "no-store"
    tokens = token_response.json()
    assert tokens["token_type"] == "Bearer" and tokens["access_token"].startswith("obs_oat_")
    assert tokens["expires_in"] == 3600

    listed = mcp_list(app_client, tokens["access_token"])
    assert listed.status_code == 200
    assert any(t["name"] == "estado_geral" for t in listed.json()["result"]["tools"])

    # refresh com rotação
    refreshed = app_client.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                                      "refresh_token": tokens["refresh_token"]})
    assert refreshed.status_code == 200
    new = refreshed.json()
    assert new["refresh_token"] != tokens["refresh_token"]
    assert mcp_list(app_client, tokens["access_token"]).status_code == 401  # access antigo revogado na rotação
    assert mcp_list(app_client, new["access_token"]).status_code == 200

    # reuso do refresh antigo = roubo provável: revoga a família toda
    reuse = app_client.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                                  "refresh_token": tokens["refresh_token"]})
    assert reuse.status_code == 400 and reuse.json()["error"] == "invalid_grant"
    assert mcp_list(app_client, new["access_token"]).status_code == 401


def connect(client, client_id: str, username: str = "diretora") -> dict:
    """Uma conexão completa (login, consentimento e troca do código). Devolve os tokens."""
    verifier, challenge = pkce()
    client.cookies.clear()  # cada conexão entra com o próprio login
    return exchange(client, client_id, get_code(client, client_id, challenge, username), verifier).json()


def renew(client, client_id: str, tokens: dict) -> dict:
    response = client.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                                 "refresh_token": tokens["refresh_token"]})
    assert response.status_code == 200, response.text
    return response.json()


def test_o_sim_vale_depois_da_renovacao_do_token(app_client):
    """O Claude renova o token de hora em hora: entre a pergunta e o "sim" pode cair uma renovação."""
    make_user("diretora", "superadmin")
    client_id = register(app_client)["client_id"]
    tokens = connect(app_client, client_id)
    assert PENDING in text_of(call(app_client, tokens["access_token"], "iniciar_transmissao"))
    for _ in range(2):
        tokens = renew(app_client, client_id, tokens)
    done = call(app_client, tokens["access_token"], "iniciar_transmissao", {"confirmado": True})
    assert not done.get("isError"), text_of(done)
    assert app_client.sim.streaming


@pytest.mark.parametrize("other", ["diretora", "socio"])
def test_uma_conexao_nao_confirma_pela_outra(app_client, other):
    make_user("diretora", "superadmin")
    make_user("socio", "superadmin")
    client_id = register(app_client)["client_id"]  # o mesmo aplicativo serve a várias conexões
    asked, answered = connect(app_client, client_id), connect(app_client, client_id, other)
    call(app_client, asked["access_token"], "iniciar_transmissao")
    assert PENDING in text_of(call(app_client, answered["access_token"], "iniciar_transmissao", {"confirmado": True}))
    assert not app_client.sim.streaming


def test_desligar_pelo_painel_vale_so_para_aquela_conexao(app_client):
    make_user("diretora", "superadmin")
    make_user("joana", "admin")
    make_user("pedro", "admin")
    client_id = register(app_client)["client_id"]
    tokens = {name: connect(app_client, client_id, name)["access_token"] for name in ("diretora", "joana", "pedro")}

    def connected() -> set[str]:
        return {name for name, token in tokens.items() if mcp_list(app_client, token).status_code == 200}

    app_client.cookies.clear()
    login(app_client, "diretora")
    assert act(app_client, "/tokens/oauth/revogar", {"client_id": client_id, "usuario": "joana"}).startswith("ok")
    assert connected() == {"diretora", "pedro"}
    assert "não estava ativa" in act(app_client, "/tokens/oauth/revogar", {"client_id": client_id, "usuario": "joana"})
    assert "não estava ativa" in act(app_client, "/tokens/oauth/revogar", {"client_id": ""})
    app_client.cookies.clear()  # quem não é superadmin só mexe na própria conexão
    login(app_client, "pedro")
    assert act(app_client, "/tokens/oauth/revogar", {"client_id": client_id, "usuario": "diretora"}).startswith("erro")
    assert connected() == {"diretora", "pedro"}


def test_codigo_reutilizado_revoga_tokens(app_client):
    make_user("diretora", "superadmin")
    client_id = register(app_client)["client_id"]
    verifier, challenge = pkce()
    code = get_code(app_client, client_id, challenge)
    tokens = exchange(app_client, client_id, code, verifier).json()
    again = exchange(app_client, client_id, code, verifier)
    assert again.status_code == 400 and again.json()["error"] == "invalid_grant"
    assert mcp_list(app_client, tokens["access_token"]).status_code == 401


def test_pkce_errado(app_client):
    make_user("diretora", "superadmin")
    client_id = register(app_client)["client_id"]
    _verifier, challenge = pkce()
    code = get_code(app_client, client_id, challenge)
    wrong, _ = pkce()
    response = exchange(app_client, client_id, code, wrong)
    assert response.status_code == 400 and response.json()["error"] == "invalid_grant"


def test_negar_volta_com_access_denied(app_client):
    make_user("diretora", "superadmin")
    client_id = register(app_client)["client_id"]
    _verifier, challenge = pkce()
    params = authorize_params(client_id, challenge)
    page = app_client.get("/oauth/authorize?" + urlencode(params))
    response = app_client.post("/oauth/authorize", data={**params, "usuario": "diretora", "senha": SENHA_TESTE,
                                                         "csrf": csrf_from(page.text)}, follow_redirects=False)
    consent = app_client.get(response.headers["location"])
    response = app_client.post("/oauth/authorize", data={**params, "csrf": csrf_from(consent.text),
                                                         "decisao": "negar"}, follow_redirects=False)
    assert response.status_code == 302
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["error"] == ["access_denied"] and query["state"] == ["estado-xyz"]


def test_senha_errada_no_login_do_oauth(app_client):
    make_user("diretora", "superadmin")
    client_id = register(app_client)["client_id"]
    _verifier, challenge = pkce()
    params = authorize_params(client_id, challenge)
    page = app_client.get("/oauth/authorize?" + urlencode(params))
    response = app_client.post("/oauth/authorize", data={**params, "usuario": "diretora", "senha": "errada-errada-1",
                                                         "csrf": csrf_from(page.text)}, follow_redirects=False)
    assert response.status_code == 401
    assert "incorretos" in response.text


@pytest.mark.parametrize(
    ("change", "expect_redirect", "error"),
    [
        ({"client_id": "obs_cli_naoexiste"}, False, "invalid_client"),
        ({"redirect_uri": "https://evil.example/cb"}, False, "invalid_request"),
        ({"code_challenge": ""}, True, "invalid_request"),
        ({"code_challenge_method": "plain"}, True, "invalid_request"),
        ({"resource": "https://outro.servidor/mcp"}, True, "invalid_target"),
    ],
)
def test_validacao_da_autorizacao(app_client, change, expect_redirect, error):
    client_id = register(app_client)["client_id"]
    _verifier, challenge = pkce()
    params = {**authorize_params(client_id, challenge), **change}
    response = app_client.get("/oauth/authorize?" + urlencode(params), follow_redirects=False)
    if expect_redirect:
        assert response.status_code == 302
        query = parse_qs(urlsplit(response.headers["location"]).query)
        assert query["error"] == [error]
        assert response.headers["location"].startswith(REDIRECT)
    else:
        assert response.status_code == 400  # nunca redireciona para URI não confiável
        assert error in response.text


def test_registro_rejeita_redirect_inseguro(app_client):
    response = app_client.post("/oauth/register", json={"redirect_uris": ["http://evil.example/cb"]})
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"


def test_cliente_confidencial_e_revogacao(app_client):
    make_user("diretora", "superadmin")
    reg = register(app_client, token_endpoint_auth_method="client_secret_basic")
    client_id, secret = reg["client_id"], reg["client_secret"]
    verifier, challenge = pkce()
    code = get_code(app_client, client_id, challenge)
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "code_verifier": verifier}
    # sem segredo: recusado antes de tocar no código
    assert app_client.post("/oauth/token", data=data).status_code == 401
    basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    response = app_client.post("/oauth/token", data=data, headers={"Authorization": f"Basic {basic}"})
    assert response.status_code == 200, response.text
    tokens = response.json()
    revoke = app_client.post("/oauth/revoke", data={"token": tokens["refresh_token"]},
                             headers={"Authorization": f"Basic {basic}"})
    assert revoke.status_code == 200
    assert mcp_list(app_client, tokens["access_token"]).status_code == 401


def test_token_de_outro_recurso_e_recusado(app_client):
    """Token emitido para outra audiência não serve no /mcp deste servidor."""
    make_user("diretora", "superadmin")
    client_id = register(app_client)["client_id"]
    verifier, challenge = pkce()
    code = get_code(app_client, client_id, challenge)
    tokens = exchange(app_client, client_id, code, verifier).json()
    with db_session() as session:
        for row in session.query(OAuthToken):
            row.resource = "https://outro.servidor/mcp"
    assert mcp_list(app_client, tokens["access_token"]).status_code == 401
