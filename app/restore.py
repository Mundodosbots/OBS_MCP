"""Volta o sistema a uma cópia de segurança (`python -m app restaurar`), com o serviço parado.

O banco restaurado é preparado à parte (conferido, com os caminhos desta instalação e migrado) e só troca de lugar com o
atual no último passo: se algo falhar antes, nada mudou. O banco atual nunca é apagado, fica guardado ao lado.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from alembic.util import CommandError

from app import backup
from app.backup import BackupError
from app.config import Settings
from app.db.migrate import upgrade_to_head
from app.settings_store import KEY_AUTOMATION, KEY_ENGINE_STATE, KEY_INSERTION, KEY_SOUND_CHECK
from app.timeutil import now_local

_PATHS = (("sponsors", "file_path"), ("sponsors", "logo_path"), ("arts", "file_path"))
# Situação do dia da cópia, que não vale mais: o modo automático volta desligado, não há inserção no ar para desfazer, o
# som das cenas é medido de novo e a próxima cópia de segurança sai logo.
_STALE = (KEY_ENGINE_STATE, KEY_INSERTION, KEY_SOUND_CHECK, backup.KEY_BACKUP)


def restore(settings: Settings, origin: str = "") -> list[str]:
    """`origin` = pasta da cópia ou um arquivo da pasta `banco` (vazio = a cópia mais nova em `data\\copias`).
    Devolve o resumo do que foi feito."""
    copy = find_copy(Path(origin) if origin else backup.primary_root(settings))
    current = backup.database_file(settings)
    settings.ensure_dirs()
    _require_stopped(current)
    partial = current.with_name(current.name + backup.PARTIAL)
    partial.unlink(missing_ok=True)
    try:
        shutil.copyfile(copy, partial)
        with closing(sqlite3.connect(partial)) as conn:
            try:
                backup.check_integrity(conn)
                conn.execute("SELECT count(*) FROM users")
            except (sqlite3.DatabaseError, BackupError) as exc:
                raise BackupError(f"A cópia {copy} não dá para usar: {backup.reason(exc)}.") from exc
        media = _restore_media(copy.parent.parent / "midia", settings.media_dir)
        try:
            upgrade_to_head(f"sqlite:///{partial.as_posix()}")
        except CommandError as exc:
            raise BackupError("Esta cópia é de uma versão mais nova do sistema. Atualize o sistema e tente de novo."
                              ) from exc
        with closing(sqlite3.connect(partial)) as conn, conn:
            missing = _rebase_paths(conn, settings.media_dir)
            conn.executemany("DELETE FROM settings WHERE key = ?", [(key,) for key in _STALE])
            users, sponsors, shown = (conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                                      for table in ("users", "sponsors", "display_log"))
        aside = _swap(partial, current)
    except OSError as exc:  # disco cheio, pendrive tirado no meio...
        raise BackupError(f"Não consegui copiar os arquivos ({backup.reason(exc)}). Nada foi trocado.") from exc
    finally:
        partial.unlink(missing_ok=True)
    summary = [
        f"Cópia restaurada: {copy}",
        f"  {users} usuário(s), {sponsors} patrocinador(es), {shown} registro(s) de exibição, "
        f"{media} arquivo(s) de mídia trazidos de volta.",
    ]
    if aside:
        summary.append(f"  O banco que estava em uso foi guardado em {aside}")
    if missing:
        summary.append("  Arquivos que não estão nem na cópia nem na pasta de mídia: " + ", ".join(missing))
    return summary


def find_copies(settings: Settings) -> list[Path]:
    """Pastas de cópia deste PC e do começo dos discos ligados a ele, a que tem a cópia mais nova primeiro."""
    roots = {backup.primary_root(settings)}
    for drive in os.listdrives():
        for place in (backup.SECOND_NAME, f"*/{backup.SECOND_NAME}"):
            try:
                roots.update(Path(drive).glob(place))
            except OSError:
                continue  # leitor de cartão vazio, disco com defeito...
    return sorted((root for root in roots if backup.database_copies(root)),
                  key=lambda root: backup.database_copies(root)[0].name, reverse=True)


def find_copy(origin: Path) -> Path:
    """A cópia mais nova no lugar dado: a pasta da cópia, a `banco`, uma pasta de fora ou até o disco inteiro."""
    if origin.is_file():
        return origin
    roots = [origin.parent if origin.name.lower() == "banco" else origin]
    roots += [Path(parent, name) for parent, folders, _files in os.walk(origin) for name in folders
              if name.lower() == backup.SECOND_NAME]
    copies = [copy for root in roots for copy in backup.database_copies(root)]
    if not copies:
        raise BackupError(f"Não achei nenhuma cópia do banco em {origin}.")
    return max(copies, key=lambda copy: copy.name)


def _require_stopped(database: Path) -> None:
    """Com o serviço rodando, trocar o banco por baixo dele estragaria os dois."""
    if not database.is_file():
        return
    try:
        with closing(sqlite3.connect(database, timeout=2)) as conn:
            # só dá para sair do modo WAL quando mais ninguém está com o banco aberto
            stopped = conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    except sqlite3.OperationalError:
        stopped = False
    except sqlite3.DatabaseError:
        stopped = True  # banco estragado: é justamente o caso de restaurar
    if not stopped:
        raise BackupError("O sistema está rodando. Pare o serviço antes de restaurar.")


def _swap(new: Path, current: Path) -> Path | None:
    """Põe o banco restaurado no lugar e guarda o atual ao lado. Se não der, o atual volta para o lugar."""
    aside = current.with_name(f"{current.stem}-antes-de-restaurar-{now_local():%Y%m%d_%H%M%S}.db")
    moved: list[tuple[Path, Path]] = []
    try:
        for suffix in ("-wal", "-shm", ""):  # um -wal do banco antigo estragaria o novo
            path = current.with_name(current.name + suffix)
            if path.exists():
                moved.append((path, path.rename(aside.with_name(aside.name + suffix))))
        os.replace(new, current)
    except OSError as exc:
        for path, renamed in reversed(moved):
            renamed.rename(path)
        raise BackupError(f"Não consegui trocar o banco ({backup.reason(exc)}). O atual continua no lugar.") from exc
    return aside if aside.exists() else None


def _restore_media(source: Path, target: Path) -> int:
    copied = 0
    current = backup.media_files(target)
    for relative, info in backup.media_files(source).items():
        old = current.get(relative)
        if old and old.st_size == info.st_size:
            continue
        backup.require_room(target, info.st_size)
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, path)
        copied += 1
    return copied


def _rebase_paths(conn: sqlite3.Connection, media_dir: Path) -> list[str]:
    """Troca o caminho dos arquivos pelo desta instalação. Devolve os nomes dos que não foram achados."""
    missing = []
    for table, column in _PATHS:
        rows = conn.execute(f"SELECT id, {column} FROM {table} WHERE {column} != ''").fetchall()
        for row_id, stored in rows:
            path = _locate(stored, media_dir)
            if path is None:
                missing.append(Path(stored).name)
            elif str(path) != stored:
                conn.execute(f"UPDATE {table} SET {column} = ? WHERE id = ?", (str(path), row_id))
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (KEY_AUTOMATION,)).fetchone()
    config = json.loads(row[0]) if row else {}
    if image := config.get("noticia_imagem_padrao"):
        path = _locate(image, media_dir)
        if path is None:
            missing.append(Path(image).name)
        else:
            config["noticia_imagem_padrao"] = str(path)
            conn.execute("UPDATE settings SET value = ? WHERE key = ?", (json.dumps(config), KEY_AUTOMATION))
    return sorted(set(missing))


def _locate(stored: str, media_dir: Path) -> Path | None:
    """O mesmo arquivo dentro da pasta de mídia atual: `D:\\X\\media\\artes\\a.png` → `<mídia>\\artes\\a.png`."""
    path = Path(stored)
    if path.is_file() and media_dir.resolve() in path.resolve().parents:
        return path
    for start in range(1, len(path.parts)):
        candidate = media_dir.joinpath(*path.parts[start:])
        if candidate.is_file():
            return candidate
    return path if path.is_file() else None
