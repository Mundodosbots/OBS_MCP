"""Atualização do banco: tudo ou nada, mesmo com o serviço antigo ainda gravando."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, event

from app.db.base import Base
from app.db.migrate import upgrade_to_head
from app.db.session import get_engine


def tables(path) -> set[str]:
    with closing(sqlite3.connect(path)) as conn:
        return {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")} - {"alembic_version"}


def test_migracoes_batem_com_os_modelos(env):
    with get_engine().connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_atualizacao_interrompida_pode_ser_repetida(tmp_path):
    """Falta de luz entre um comando e outro: o banco volta inteiro à versão de antes, e a tentativa seguinte funciona."""
    path = tmp_path / "novo.db"

    def power_cut(_conn, _cursor, statement, *_args):
        if "CREATE TABLE sponsors" in statement:
            raise RuntimeError("queda de energia")

    event.listen(Engine, "before_cursor_execute", power_cut)
    try:
        with pytest.raises(RuntimeError, match="queda de energia"):
            upgrade_to_head(f"sqlite:///{path.as_posix()}")
    finally:
        event.remove(Engine, "before_cursor_execute", power_cut)
    assert tables(path) == set()
    upgrade_to_head(f"sqlite:///{path.as_posix()}")
    assert "sponsors" in tables(path)


def test_atualizacao_espera_o_servico_antigo_terminar_de_gravar(tmp_path):
    path = tmp_path / "em_uso.db"
    writer = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.5, lambda: (writer.execute("COMMIT"), writer.close()))
    release.start()
    upgrade_to_head(f"sqlite:///{path.as_posix()}")
    release.join()
    assert "sponsors" in tables(path)
