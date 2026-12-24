"""Usuários, senhas, bloqueio por tentativas, permissões e tokens pessoais."""

from __future__ import annotations

from datetime import timedelta

import pytest
from argon2 import Type

from app.auth import tokens, users
from app.auth.passwords import WeakPassword
from app.auth.permissions import ROLE_ADMIN, ROLE_OPERATOR, ROLE_SUPERADMIN, Principal, can_manage, permissions_for
from app.db.models import PersonalToken, User
from app.db.session import db_session
from app.timeutil import now_utc
from tests.conftest import REAL_HASHER, SENHA_TESTE, make_user


def principal(username: str) -> Principal:
    with db_session() as session:
        return users.principal_for_user(session.query(User).filter_by(username=username).one(), kind="sessao")


def authenticate(username: str, password: str, ip: str = "1.1.1.1") -> users.LoginResult:
    with db_session() as session:
        return users.authenticate(session, username, password, ip)


# -------------------------------------------------------------------- senhas
def test_as_senhas_de_verdade_custam_caro_para_adivinhar():
    """Os testes usam um custo mínimo; o do sistema não pode baixar sem alguém perceber."""
    assert REAL_HASHER.type is Type.ID
    assert REAL_HASHER.time_cost >= 3 and REAL_HASHER.memory_cost >= 64 * 1024


@pytest.mark.parametrize("password", ["curta", " espaco-no-comeco", "espaco-no-fim "])
def test_senha_ruim_e_recusada(env, password):
    with pytest.raises(WeakPassword):
        make_user("fraco", ROLE_OPERATOR, password=password)


def test_a_senha_nao_fica_guardada(env):
    make_user("joao", ROLE_OPERATOR)
    with db_session() as session:
        stored = session.query(User).one().password_hash
    assert stored.startswith("$argon2id$") and SENHA_TESTE not in stored


# --------------------------------------------------------------------- login
def test_login_certo_e_errado(env):
    make_user("joao", ROLE_OPERATOR, ["ver_estado"])
    assert authenticate("JOAO", SENHA_TESTE).user is not None
    wrong, unknown = authenticate("joao", "errada-errada"), authenticate("ninguem", SENHA_TESTE)
    assert wrong.user is None and unknown.user is None
    assert wrong.error == unknown.error  # não conta quais usuários existem


def test_cinco_erros_bloqueiam_so_quem_errou(env):
    make_user("maria", ROLE_OPERATOR)
    for _ in range(5):
        authenticate("maria", "errada-errada", "2.2.2.2")
    blocked = authenticate("maria", SENHA_TESTE, "2.2.2.2")
    assert blocked.user is None and "Muitas tentativas" in blocked.error
    assert authenticate("maria", SENHA_TESTE, "3.3.3.3").user is not None


def test_usuario_inativo_nao_entra(env):
    uid = make_user("inativo", ROLE_OPERATOR)
    with db_session() as session:
        session.get(User, uid).active = False
    assert authenticate("inativo", SENHA_TESTE).user is None


# ---------------------------------------------------------------- permissões
def test_permissoes_por_papel():
    assert "sistema" in permissions_for(ROLE_SUPERADMIN, None)
    admin = permissions_for(ROLE_ADMIN, None)
    assert "sistema" not in admin and "usuarios" in admin
    assert permissions_for(ROLE_OPERATOR, ["cortar_cameras", "sistema", "inexistente"]) == {"cortar_cameras"}


def test_quem_pode_mexer_em_quem(env):
    make_user("adm", ROLE_ADMIN)
    make_user("oper", ROLE_OPERATOR, ["ver_estado", "cortar_cameras"])
    adm, oper = principal("adm"), principal("oper")
    assert can_manage(adm, ROLE_OPERATOR) and not can_manage(adm, ROLE_ADMIN)
    with db_session() as session, pytest.raises(users.UserError):
        users.create_user(session, actor=adm, username="outroadm", password=SENHA_TESTE, role=ROLE_ADMIN)
    with db_session() as session:
        users.create_user(session, actor=adm, username="oper2", password=SENHA_TESTE, role=ROLE_OPERATOR,
                          permissions=["noticias"])
    with db_session() as session:
        me = session.query(User).filter_by(username="oper").one()
        with pytest.raises(users.UserError):  # ninguém aumenta as próprias permissões
            users.update_user(session, actor=oper, user=me, permissions=["ver_estado", "transmissao"])
        users.update_user(session, actor=oper, user=me, permissions=["ver_estado", "cortar_cameras"], display_name="Op")


def test_o_sistema_nao_fica_sem_superadmin(env):
    make_user("diretora", ROLE_SUPERADMIN)
    make_user("socio", ROLE_SUPERADMIN)
    with db_session() as session:
        other = session.query(User).filter_by(username="diretora").one()
        users.update_user(session, actor=principal("socio"), user=other, role=ROLE_ADMIN)
    with db_session() as session:
        last = session.query(User).filter_by(username="socio").one()
        for actor in ("diretora", "socio"):  # um admin não mexe em superadmin, e ninguém se desativa
            with pytest.raises(users.UserError):
                users.update_user(session, actor=principal(actor), user=last, active=False)


# ----------------------------------------------------------- tokens pessoais
def check(raw: str) -> Principal | None:
    with db_session() as session:
        return tokens.principal_from_bearer(session, raw, ip="9.9.9.9", resource_ok=lambda _resource: True)


def create_token(uid: int, **data) -> tuple[str, int]:
    with db_session() as session:
        raw, token = tokens.create_personal_token(session, user=session.get(User, uid), name="teste", **data)
        return raw, token.id


def test_token_pessoal(env):
    uid = make_user("agente", ROLE_OPERATOR, ["ver_estado", "cortar_cameras", "noticias"])
    raw, _ = create_token(uid)
    only_read, only_read_id = create_token(uid, permissions=["ver_estado"])
    with pytest.raises(tokens.TokenError):  # um token não pode mais que o dono
        create_token(uid, permissions=["sistema"])
    assert raw.startswith("obs_pat_")
    owner = check(raw)
    assert (owner.username, owner.credential_kind) == ("agente", "token") and owner.has("cortar_cameras")
    assert check(only_read).permissions == {"ver_estado"}
    assert check(raw + "x") is None and check("qualquer-coisa") is None
    with db_session() as session:
        assert raw not in {row.token_hash for row in session.query(PersonalToken)}  # nem o banco sabe o token
        tokens.revoke_personal_token(session, session.get(PersonalToken, only_read_id))
    assert check(only_read) is None
    with db_session() as session:
        session.get(User, uid).active = False
    assert check(raw) is None


def test_token_acompanha_as_permissoes_do_dono(env):
    uid = make_user("agente", ROLE_OPERATOR, ["ver_estado", "cortar_cameras"])
    raw, _ = create_token(uid)
    with db_session() as session:
        session.get(User, uid).permissions = ["ver_estado"]
    assert check(raw).permissions == {"ver_estado"}


def test_token_vencido(env):
    raw, _ = create_token(make_user("temp", ROLE_OPERATOR, ["ver_estado"]), expires_at=now_utc() - timedelta(seconds=1))
    assert check(raw) is None
