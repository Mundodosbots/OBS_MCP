"""Atualização do banco: tudo ou nada, mesmo com o serviço antigo ainda gravando."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, event

from app import ops
from app.arts import service as arts
from app.db.base import Base
from app.db.migrate import alembic_config, upgrade_to_head
from app.db.models import Art, DisplayLog
from app.db.session import db_session, get_engine
from app.sponsors import service as sponsors
from app.timeutil import now_local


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


def test_quem_ja_usava_nao_perde_nada_ao_atualizar(tmp_path):
    """As telas chegaram com o sistema já no ar: o patrocinador de antes continua inteiro e em tela cheia, em todos os programas."""
    url = f"sqlite:///{(tmp_path / 'antigo.db').as_posix()}"
    command.upgrade(alembic_config(url), "0001")
    old = {"id": 7, "name": "Mercado Exemplo", "slug": "mercado-exemplo", "phrase": "Preço baixo", "phone": "", "instagram": "",
           "logo_path": "", "material_type": "arquivo", "scene_name": "", "scene_uuid": "", "file_path": "C:/a.png",
           "file_kind": "imagem", "duration_s": 9.5, "active": 1, "notes": "", "created_at": "2026-12-01 10:00:00",
           "updated_at": "2026-12-01 10:00:00", "show_count": 3, "last_failure": ""}
    with closing(sqlite3.connect(tmp_path / "antigo.db")) as conn, conn:
        conn.execute(f"INSERT INTO sponsors ({', '.join(old)}) VALUES ({', '.join('?' * len(old))})", tuple(old.values()))
    upgrade_to_head(url)
    with closing(sqlite3.connect(tmp_path / "antigo.db")) as conn:
        conn.row_factory = sqlite3.Row
        now = dict(conn.execute("SELECT * FROM sponsors").fetchone())
    new = {"level": "apoio", "on_card": 1, "on_full": 1, "program_ids": "[]", "gap_min": None}
    assert now.items() >= (old | new).items()


def test_item_cadastrado_antes_dos_campos_livres_continua_na_tela(tmp_path):
    url = f"sqlite:///{(tmp_path / 'antigo.db').as_posix()}"
    command.upgrade(alembic_config(url), "0002")
    old = {"id": 3, "list_name": "produtos", "title": "Mel", "subtitle": "", "text": "", "price": "R$ 20", "group_name": "", "contact": "",
           "highlight": 0, "position": 0, "active": 1, "created_by": "ana", "created_at": "2026-12-01 10:00:00",
           "updated_at": "2026-12-01 10:00:00"}
    with closing(sqlite3.connect(tmp_path / "antigo.db")) as conn, conn:
        conn.execute(f"INSERT INTO items ({', '.join(old)}) VALUES ({', '.join('?' * len(old))})", tuple(old.values()))
    upgrade_to_head(url)
    with closing(sqlite3.connect(tmp_path / "antigo.db")) as conn:
        conn.row_factory = sqlite3.Row
        assert dict(conn.execute("SELECT * FROM items").fetchone()).items() >= (old | {"extra": "{}"}).items()


def test_numero_de_patrocinador_excluido_nao_volta(env):
    """O comprovante de exibições é guardado por número: um patrocinador novo não pode herdar as do antigo."""
    old = sponsors.create_sponsor({"name": "Mercado Exemplo"})
    with db_session() as session:
        session.add(DisplayLog(kind="patrocinador", sponsor_id=old.id, sponsor_name=old.name, result="exibido"))
    sponsors.delete_sponsor(old.id)
    new = sponsors.create_sponsor({"name": "Padaria Exemplo"})
    today = now_local().date()
    assert ops.display_history(today, today, sponsor_id=new.id) == ([], {})
    assert ops.display_history(today, today, sponsor_id=old.id)[1] == {"exibido": 1}


def test_numero_de_arte_excluida_nao_volta(env):
    """O Claude cita as artes pelo número ("arte:12"): depois de excluída, ele não pode virar outra imagem."""
    def add() -> int:
        with db_session() as session:
            art = Art(name="Natal", kind="imagem", origin="criada", file_path="")
            session.add(art)
            session.flush()
            return art.id

    first = add()
    arts.delete_art(first)
    assert add() != first
