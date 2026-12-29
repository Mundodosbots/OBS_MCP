"""Linha de comando: `python -m app <comando>` (sem comando, sobe o sistema)."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
import threading
from pathlib import Path

from sqlalchemy import select

from app import settings_store
from app.auth.passwords import MIN_PASSWORD_LENGTH, WeakPassword, hash_password, validate_password
from app.auth.permissions import ROLE_SUPERADMIN
from app.auth.sessions import destroy_user_sessions
from app.auth.users import UserError, check_username, create_user, normalize_username
from app.backup import BackupError, database_copies, made_at, upgrade_database
from app.config import get_settings
from app.db.models import LoginAttempt, User
from app.db.session import db_session, init_engine
from app.obs import local
from app.obs.client import ObsError
from app.restore import find_copies, find_copy, restore

SHUTDOWN_S = 5  # espera por conexões abertas; depois disso o modo automático devolve a câmera


def _open_database() -> None:
    settings = get_settings()
    settings.ensure_dirs()
    upgrade_database(settings)
    init_engine(settings.effective_database_url)
    settings_store.clear_cache()


def _find_user(username: str) -> User | None:
    with db_session() as session:
        return session.scalar(select(User).where(User.username == username))


def _ask_username() -> str:
    while True:
        try:
            return check_username(input("Usuário do superadmin: "))
        except UserError as exc:
            print(exc, "Tente de novo.")


def _ask_password() -> str:
    while True:
        password = getpass.getpass(f"Senha (mínimo {MIN_PASSWORD_LENGTH} letras; nada aparece enquanto você digita): ")
        try:
            validate_password(password)
        except WeakPassword as exc:
            print(exc, "Tente de novo.")
            continue
        if password == getpass.getpass("Repita a senha: "):
            return password
        print("As senhas não são iguais. Tente de novo.")


def serve(args: argparse.Namespace) -> None:
    import uvicorn

    settings = get_settings()
    settings.port = args.port or settings.port  # vai no endereço das telas e do GC que o OBS abre
    uvicorn.run("app.main:create_app", factory=True, host=args.host or settings.host, port=settings.port,
                proxy_headers=True, forwarded_allow_ips=settings.forwarded_allow_ips,
                log_config=None,  # os avisos e erros do servidor vão para o mesmo log do sistema
                log_level=settings.log_level.lower(), access_log=False, timeout_graceful_shutdown=SHUTDOWN_S)


def migrate(_args: argparse.Namespace) -> None:
    _open_database()
    print("Banco pronto:", get_settings().effective_database_url)


def connect_obs(_args: argparse.Namespace) -> None:
    _open_database()
    problem = asyncio.run(local.adopt())
    print("Porta e senha lidas do OBS deste PC.", f"Falta ele responder: {problem}" if problem else "O OBS respondeu.")


def _pick(question: str, options: list[str]) -> int:
    print(question)
    for position, text in enumerate(options, 1):
        print(f"  {position}. {text}")
    while True:
        answer = input("Digite o número (só Enter = o 1): ").strip() or "1"
        if answer.isdecimal() and 1 <= int(answer) <= len(options):
            return int(answer) - 1
        print("Digite só o número.")


def _ask_copy_folder() -> Path:
    print("Em que pasta está a cópia? Abra essa pasta no Explorador de Arquivos, copie o endereço da barra de cima e cole aqui.")
    while True:
        typed = input("Endereço da pasta (só Enter = desistir): ").strip().strip('"')
        if not typed:
            raise BackupError("Nenhuma cópia foi escolhida.")
        print("Procurando...")
        try:
            return find_copy(Path(typed)).parent.parent
        except BackupError as exc:
            print(exc, "Confira o endereço e tente de novo.")


def _choose_copy() -> str:
    elsewhere, roots = "Está em outra pasta", find_copies(get_settings())
    if len(roots) > 1:
        picked = _pick("Trazer a cópia de qual pasta?", [*map(str, roots), elsewhere])
        roots = roots[picked:picked + 1]
    elif not roots:
        print("Não achei nenhuma cópia neste PC nem no começo dos discos ligados a ele.")
    root = roots[0] if roots else _ask_copy_folder()
    while True:
        copies = database_copies(root)
        picked = _pick(f"Cópias em {root}. Trazer a de qual dia?",
                       [*(f"{made_at(copy):%d/%m/%Y às %H:%M}" for copy in copies), elsewhere])
        if picked < len(copies):
            return str(copies[picked])
        root = _ask_copy_folder()


def restore_copy(args: argparse.Namespace) -> None:
    print("\n".join(restore(get_settings(), _choose_copy() if args.escolher else args.origem)))


def create_superadmin(args: argparse.Namespace) -> None:
    _open_database()
    if args.se_nao_existir:
        with db_session() as session:
            found = session.scalar(select(User).where(User.role == ROLE_SUPERADMIN, User.active.is_(True)))
        if found is not None:
            print(f"Já existe um superadmin ativo ('{found.username}'). Nada a fazer.")
            return
    username = check_username(args.usuario) if args.usuario else _ask_username()
    if found := _find_user(username):
        raise UserError(f"O usuário '{username}' já existe (papel: {found.role}). Para trocar a senha dele use: "
                        "python -m app resetar-senha")
    password = _ask_password()
    with db_session() as session:
        create_user(session, actor=None, username=username, password=password, role=ROLE_SUPERADMIN)
    print(f"Superadmin '{username}' criado. Entre no painel com ele.")


def reset_password(args: argparse.Namespace) -> None:
    _open_database()
    username = normalize_username(args.usuario or input("Usuário: "))
    found = _find_user(username)
    if found is None:
        raise UserError(f"Usuário '{username}' não encontrado.")
    password = _ask_password()
    with db_session() as session:
        user = session.get(User, found.id)
        user.password_hash, user.active = hash_password(password), True
        destroy_user_sessions(session, user.id)
        session.query(LoginAttempt).filter(LoginAttempt.username == username).delete()
    print(f"Senha de '{username}' trocada. Os bloqueios dele foram limpos e as sessões abertas, encerradas.")


def simulator(args: argparse.Namespace) -> None:
    from app.obs.simulator import SimulatorThread, demo

    sim = SimulatorThread(demo(), args.port).start()
    print(f"OBS simulado no ar. Na tela Sistema use: endereço 127.0.0.1, porta {sim.port}, sem senha. "
          "Para sair, Ctrl+C.", flush=True)
    threading.Event().wait()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app", description="OBS Agente: painel, Claude e modo automático.")
    parser.set_defaults(func=serve, host=None, port=None)
    commands = parser.add_subparsers(title="comandos", metavar="")

    p = commands.add_parser("serve", help="sobe o sistema (é o que o serviço do Windows faz)")
    p.add_argument("--host")
    p.add_argument("--port", type=int)

    p = commands.add_parser("migrar", help="cria ou atualiza o banco, guardando antes uma cópia dele")
    p.set_defaults(func=migrate)

    p = commands.add_parser("conectar-obs", help="usa a porta e a senha que o OBS deste PC guardou, sem mostrar a senha")
    p.set_defaults(func=connect_obs)

    p = commands.add_parser("restaurar", help="volta o banco e as mídias de uma cópia de segurança, com o serviço parado")
    p.add_argument("origem", nargs="?", default="",
                   help="pasta da cópia, ou um arquivo da pasta 'banco' (sem isto, a cópia mais nova deste PC)")
    p.add_argument("--escolher", action="store_true", help="procura nos discos ligados ao PC, ou na pasta que a pessoa disser, e pergunta qual usar")
    p.set_defaults(func=restore_copy)

    p = commands.add_parser("criar-superadmin", help="cria o usuário que manda em tudo")
    p.add_argument("--usuario")
    p.add_argument("--se-nao-existir", action="store_true", help="não faz nada se já houver um")
    p.set_defaults(func=create_superadmin)

    p = commands.add_parser("resetar-senha", help="troca a senha de um usuário")
    p.add_argument("--usuario")
    p.set_defaults(func=reset_password)

    p = commands.add_parser("simulador", help="abre um OBS de mentira, para conhecer o painel sem mexer no de verdade")
    p.add_argument("--port", type=int, default=4460)
    p.set_defaults(func=simulator)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except (BackupError, ObsError, UserError) as exc:
        print("Não deu certo:", exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
