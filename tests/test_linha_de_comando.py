"""`python -m app`: o que o instalador e o README usam."""

from __future__ import annotations

import os
import shutil
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import __main__ as cli
from app import backup, settings_store
from app.backup import BackupService
from app.config import REPO_DIR, get_settings, reset_settings_cache
from app.db.models import Art, Sponsor, User
from app.db.session import db_session, get_engine
from app.main import create_app
from app.services import get_services
from app.settings_store import KEY_AUTOMATION, KEY_ENGINE_STATE, AutomationConfig
from tests.conftest import SENHA_TESTE, login, make_user
from tests.test_backup import with_media, write


@pytest.fixture
def typed(monkeypatch):
    """O que a pessoa digita: usuários no `input` e senhas no `getpass`, na ordem."""
    users, passwords = [], []
    monkeypatch.setattr("builtins.input", lambda _prompt: users.pop(0))
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: passwords.pop(0))
    return users, passwords


def all_users() -> dict[str, User]:
    with db_session() as session:
        return {user.username: user for user in session.query(User)}


def test_erro_do_servidor_vai_para_o_log_do_sistema(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as busy:
        port = str(busy.getsockname()[1])
        result = subprocess.run(
            [sys.executable, "-m", "app", "serve", "--port", port], cwd=REPO_DIR, capture_output=True, timeout=60,
            env=os.environ | {"DATA_DIR": str(tmp_path), "MEDIA_DIR": str(tmp_path / "media"), "LOG_TO_CONSOLE": "false",
                              "OBS_PORT": port, "START_BACKGROUND_TASKS": "false"})
    assert result.returncode != 0
    assert f"('127.0.0.1', {port})" in (tmp_path / "logs" / "app.log").read_text(encoding="utf-8")


def test_criar_o_primeiro_usuario(env, typed, capsys):
    users, passwords = typed
    users += ["João Silva", "Diretora"]
    passwords += ["curta", SENHA_TESTE, "outra-senha-123", SENHA_TESTE, SENHA_TESTE]
    assert cli.main(["criar-superadmin"]) == 0
    out = capsys.readouterr().out
    assert "não leva espaço" in out and "pelo menos" in out and "não são iguais" in out and SENHA_TESTE not in out
    assert {name: user.role for name, user in all_users().items()} == {"diretora": "superadmin"}
    # é o que o instalador chama toda vez: não pergunta nada de novo
    assert cli.main(["criar-superadmin", "--se-nao-existir"]) == 0
    assert "Nada a fazer" in capsys.readouterr().out
    assert cli.main(["criar-superadmin", "--usuario", "diretora"]) == 1
    assert "já existe" in capsys.readouterr().err


def test_trocar_a_senha_esquecida(env, typed, capsys):
    make_user("joana", "operador", ["ver_estado"])
    with db_session() as session:
        session.query(User).one().active = False
    typed[1].extend(["senha-nova-456", "senha-nova-456"])
    assert cli.main(["resetar-senha", "--usuario", "Joana"]) == 0
    with TestClient(create_app(env)) as client:
        assert login(client, "joana").status_code == 401  # a antiga
        assert login(client, "joana", "senha-nova-456").status_code == 303
    assert cli.main(["resetar-senha", "--usuario", "ninguem"]) == 1
    assert "não encontrado" in capsys.readouterr().err


def test_banco_novo(tmp_path, monkeypatch, env, capsys):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "outro"))
    reset_settings_cache()
    assert cli.main(["migrar"]) == 0
    assert "Banco pronto" in capsys.readouterr().out and (tmp_path / "outro" / "obs_agente.db").is_file()


def test_ajuda_em_portugues(capsys):
    with pytest.raises(SystemExit) as done:
        cli.main(["--help"])
    assert done.value.code == 0 and "restaurar" in capsys.readouterr().out


# ------------------------------------------------------------------ restaurar
@pytest.fixture
async def flash_drive(env, tmp_path) -> Path:
    """Cópia no pendrive, feita por uma instalação com usuário, patrocinador e arte, com o modo automático ligado."""
    with_media(env)
    make_user("diretora", "superadmin")
    settings_store.save(KEY_AUTOMATION, AutomationConfig(
        noticia_imagem_padrao=str(write(env.media_dir / "padrao.jpg", b"padrao"))))
    settings_store.set_raw(KEY_ENGINE_STATE, {"modo": "LIGADO"})
    cfg = settings_store.system()
    cfg.copia_segunda_pasta = str(tmp_path / "pendrive")
    settings_store.save(settings_store.KEY_SYSTEM, cfg)
    await BackupService(env).run_now()
    get_engine().dispose()
    return tmp_path / "pendrive"


def test_restaurar_num_pc_novo(flash_drive, env, tmp_path, monkeypatch, capsys):
    """Disco perdido: outra instalação, em outra pasta, volta com tudo só com o que está no pendrive."""
    shutil.rmtree(env.media_dir)
    new = tmp_path / "pc novo"
    monkeypatch.setenv("DATA_DIR", str(new / "data"))
    monkeypatch.setenv("MEDIA_DIR", str(new / "media"))
    reset_settings_cache()
    settings_store.clear_cache()
    assert cli.main(["restaurar", str(flash_drive)]) == 0
    out = capsys.readouterr().out
    assert "1 usuário(s), 1 patrocinador(es)" in out and "5 arquivo(s) de mídia" in out
    settings = get_settings()
    with TestClient(create_app(settings)) as client:
        assert login(client, "diretora").status_code == 303  # a mesma senha
        assert get_services().engine.display_state() == "DESLIGADO"
    with db_session() as session:
        sponsor, art = session.query(Sponsor).one(), session.query(Art).one()
    for path, content in ((sponsor.file_path, b"video"), (sponsor.logo_path, b"logo"), (art.file_path, b"arte"),
                          (settings_store.automation().noticia_imagem_padrao, b"padrao")):
        assert settings.media_dir in Path(path).parents and Path(path).read_bytes() == content


def test_restaurar_perguntando_qual(flash_drive, env, tmp_path, monkeypatch, typed, capsys):
    """O restaurar.ps1 usa assim: a pessoa não precisa saber o endereço da cópia."""
    monkeypatch.setattr("app.restore.os.listdrives", lambda: [str(tmp_path), str(tmp_path / "leitor vazio")])
    [copy] = backup.database_copies(flash_drive / backup.SECOND_NAME)
    for day, name in (("2026-01-31", "Padaria Exemplo"), ("2026-01-30", "Ótica Exemplo")):
        older = Path(shutil.copyfile(copy, copy.with_name(f"obs_agente_{day}_030004.db")))
        with closing(sqlite3.connect(older)) as conn, conn:
            conn.execute("UPDATE sponsors SET name = ?", (name,))
    copy.unlink()
    typed[0].extend(["7", "2", ""])
    assert cli.main(["restaurar", "--escolher"]) == 0
    out = capsys.readouterr().out
    assert f"2. {flash_drive / backup.SECOND_NAME}" in out and "3. Está em outra pasta" in out and "Digite só o número" in out
    assert "1. 31/01/2026 às 03:00" in out and "2. 30/01/2026 às 03:00" in out
    with db_session() as session:
        assert session.query(Sponsor).one().name == "Padaria Exemplo"


@pytest.mark.parametrize("folder", ["Backup/Radio", "Users/ana/OneDrive/Copia"])
@pytest.mark.parametrize("answer", ['"{copy}"', "{copy}/copia-obs-agente", "{copy}/copia-obs-agente/banco", "{drive}"])
def test_restaurar_dizendo_a_pasta(flash_drive, env, tmp_path, monkeypatch, typed, capsys, folder, answer):
    """A cópia está mais fundo do que o sistema procura: a pessoa cola o endereço (com as aspas do Windows, ou só o disco)."""
    drive = tmp_path / "disco"
    copy = drive / folder
    copy.parent.mkdir(parents=True)
    flash_drive.rename(copy)
    shutil.rmtree(backup.primary_root(env))
    monkeypatch.setattr("app.restore.os.listdrives", lambda: [str(drive)])
    (tmp_path / "vazia").mkdir()
    typed[0].extend([str(tmp_path / "vazia"), "X:\\não existe", answer.format(copy=copy, drive=drive), "1"])
    assert cli.main(["restaurar", "--escolher"]) == 0
    out = capsys.readouterr().out
    assert out.count("Confira o endereço") == 2 and f"Cópia restaurada: {copy}" in out


def test_restaurar_de_outra_pasta_ou_desistir(flash_drive, env, monkeypatch, typed, capsys):
    monkeypatch.setattr("app.restore.os.listdrives", list)
    typed[0].extend(["2", str(flash_drive), "1"])  # a deste PC foi achada, mas não é a que a pessoa quer
    assert cli.main(["restaurar", "--escolher"]) == 0
    assert f"Cópia restaurada: {flash_drive}" in capsys.readouterr().out
    typed[0].extend(["2", ""])
    assert cli.main(["restaurar", "--escolher"]) == 1
    assert "Nenhuma cópia foi escolhida" in capsys.readouterr().err


def test_restaurar_por_cima_de_um_banco_estragado(flash_drive, env, capsys):
    database = backup.database_file(env)
    database.write_bytes(b"lixo" * 5000)
    assert cli.main(["restaurar"]) == 0  # sem dizer de onde: a cópia mais nova deste PC
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT name FROM sponsors").fetchall() == [("Mercado Exemplo",)]
    assert "foi guardado em" in capsys.readouterr().out


def test_pendrive_tirado_no_meio(flash_drive, env, monkeypatch, capsys):
    shutil.rmtree(env.media_dir)

    def gone(*_args):
        raise FileNotFoundError(3, "caminho não encontrado")

    monkeypatch.setattr("app.restore.shutil.copy2", gone)
    assert cli.main(["restaurar", str(flash_drive)]) == 1
    assert "Nada foi trocado" in capsys.readouterr().err
    assert not list(env.data_dir.glob("*antes-de-restaurar*")) and list(all_users()) == ["diretora"]


def test_sem_copia_avisa(env, tmp_path, capsys):
    assert cli.main(["restaurar", str(tmp_path)]) == 1
    assert "Não achei nenhuma cópia" in capsys.readouterr().err
