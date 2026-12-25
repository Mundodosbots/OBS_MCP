"""Cópia de segurança diária do banco e das mídias (artes, vídeos e logos dos patrocinadores), com rotação.

Uma cópia fica em `data\\copias` (protege de banco estragado e de exclusão por engano). A outra, se configurada na tela
Sistema, fica numa pasta em outro disco: é a que salva quando o HD morre. O `.env`, a chave secreta e a senha do OBS
nunca entram, porque a segunda pasta pode ser um pendrive ou uma pasta na nuvem.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import shutil
import sqlite3
import threading
import time
from collections.abc import Iterable
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from sqlalchemy.engine import make_url

from app import settings_store
from app.config import REPO_DIR, Settings
from app.db.migrate import needs_upgrade, upgrade_to_head
from app.settings_store import KEY_SYSTEM
from app.tasks import BackgroundTasks
from app.timeutil import fmt_local, now_local, now_utc, to_local

log = logging.getLogger(__name__)

KEY_BACKUP = "copia_seguranca"  # resultado da última cópia (tabela settings)
SECOND_NAME = "copia-obs-agente"  # dentro da segunda pasta, o sistema só mexe aqui
PREFIX, STAMP = "obs_agente_", "%Y-%m-%d_%H%M%S"  # obs_agente_2026-01-31_030004.db
PARTIAL = ".parcial"
TEMPORARY_MEDIA = {"noticias"}  # o sistema baixa de novo

KEEP_DAYS = 14  # a última cópia de cada um dos 14 dias mais recentes
KEEP_RECENT = 5  # e as 5 mais novas, mesmo que sejam do mesmo dia
RUN_HOUR = 3  # a cópia do dia: na primeira chance depois das 3h (fora da programação)
CHECK_S = 300.0
RETRY_S = 3600.0
LATE = timedelta(hours=48)
CHUNK = 4 * 1024 * 1024
COPY_RATE = 20 * 1024 * 1024  # bytes/s: o OBS pode estar tocando ou gravando vídeo no mesmo disco
MIN_FREE = 500 * 1024 * 1024  # a cópia não pode encher o disco

_DISK_FULL = {39, 112}  # códigos do Windows
_NOT_FOUND = {3, 21, 53, 55, 67, 433, 1167}


class BackupError(ValueError):
    """Mensagem amigável (pt-BR)."""


class _Cancelled(Exception):
    """O serviço está parando."""


class FolderStatus(BaseModel):
    pasta: str
    ultima: datetime | None = None  # última cópia que deu certo
    erro: str = ""  # por que a última tentativa falhou
    mesmo_disco: bool = False  # segunda pasta no mesmo disco do sistema: não salva se o HD morrer


# ------------------------------------------------------------------ pastas e arquivos
def database_file(settings: Settings) -> Path:
    return Path(make_url(settings.effective_database_url).database or "")


def primary_root(settings: Settings) -> Path:
    return settings.data_dir / "copias"


def second_root(folder: str) -> Path:
    path = Path(folder)
    return path if path.name.lower() == SECOND_NAME else path / SECOND_NAME


def database_copies(root: Path) -> list[Path]:
    """Cópias do banco guardadas, da mais nova para a mais antiga (a data está no nome)."""
    return sorted((root / "banco").glob(f"{PREFIX}*.db"), reverse=True)


def made_at(copy: Path) -> datetime:
    return datetime.strptime(copy.stem, f"{PREFIX}{STAMP}")


def media_files(folder: Path) -> dict[Path, os.stat_result]:
    """Arquivos de mídia que valem cópia, pelo caminho relativo."""
    files: dict[Path, os.stat_result] = {}
    for top in folder.iterdir() if folder.is_dir() else ():
        if top.name.lower() in TEMPORARY_MEDIA:
            continue
        for path in top.rglob("*") if top.is_dir() else (top,):
            try:
                if path.is_file() and not path.name.endswith(PARTIAL):
                    files[path.relative_to(folder)] = path.stat()
            except FileNotFoundError:
                pass  # apagado enquanto a lista era feita
    return files


def reason(exc: Exception) -> str:
    if isinstance(exc, sqlite3.Error):
        if "full" in str(exc):
            return "o disco está cheio"
        if isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError):
            return "o banco de dados está com defeito"
    if isinstance(exc, OSError):
        code = getattr(exc, "winerror", None)
        if exc.errno == errno.ENOSPC or code in _DISK_FULL:
            return "o disco está cheio"
        if isinstance(exc, FileNotFoundError) or code in _NOT_FOUND:
            return "a pasta não foi encontrada (o disco está ligado neste PC?)"
        if isinstance(exc, PermissionError):
            return "sem permissão para gravar, ou arquivo em uso"
    return str(exc)


def require_room(folder: Path, size: int) -> None:
    free = shutil.disk_usage(folder).free
    if free - size < MIN_FREE:
        raise BackupError(f"o disco está quase cheio ({free // (1024 * 1024)} MB livres)")


# ------------------------------------------------------------------ banco
def check_integrity(conn: sqlite3.Connection) -> None:
    if [row[0] for row in conn.execute("PRAGMA integrity_check")] != ["ok"]:
        raise BackupError("o banco de dados está com defeito")


def save_database(database: Path, root: Path) -> list[Path]:
    """Cópia consistente (API de backup do SQLite, com o sistema gravando) num arquivo só. Só vale, e só então as mais
    antigas saem, depois de conferida. Devolve as cópias que ficaram."""
    folder = root / "banco"
    folder.mkdir(parents=True, exist_ok=True)
    require_room(folder, database.stat().st_size)
    final = folder / f"{PREFIX}{now_local():{STAMP}}.db"
    partial = final.with_name(final.name + PARTIAL)
    try:
        # mode=rw: se o banco não existir, dá erro em vez de "copiar" um banco vazio
        with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=rw", uri=True, timeout=30)) as source, \
                closing(sqlite3.connect(partial)) as copy:
            source.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")  # um arquivo só, sem -wal ao lado
            check_integrity(copy)  # antes do VACUUM, que esconderia um defeito do banco em uso
            _forget_password(copy)
            check_integrity(copy)
        os.replace(partial, final)
    finally:
        partial.unlink(missing_ok=True)
    return _rotate(root)


def _forget_password(copy: sqlite3.Connection) -> None:
    """Tira a senha do OBS da cópia. O VACUUM refaz o arquivo, para ela não sobrar em pedaços livres dele."""
    copy.execute("UPDATE settings SET value = json_remove(value, '$.obs_password') WHERE key = ?", (KEY_SYSTEM,))
    copy.commit()
    copy.execute("VACUUM")


def _rotate(root: Path) -> list[Path]:
    copies = database_copies(root)
    last_of_day: dict[str, Path] = {}
    for copy in copies:
        last_of_day.setdefault(copy.name[len(PREFIX):len(PREFIX) + 10], copy)
    keep = {*copies[:KEEP_RECENT], *list(last_of_day.values())[:KEEP_DAYS]}
    for copy in copies:
        if copy not in keep:
            copy.unlink()
    return [copy for copy in copies if copy in keep]


def upgrade_database(settings: Settings) -> None:
    """Aplica as migrações. Se o banco já tem dados e vai mudar, guarda antes uma cópia dele."""
    url = settings.effective_database_url
    if needs_upgrade(url):
        copies = save_database(database_file(settings), primary_root(settings))
        log.info("Cópia do banco antes de atualizar: %s", copies[0])
    upgrade_to_head(url)


def _names_in_use(copies: Iterable[Path]) -> set[str]:
    """Nomes (sem extensão) dos arquivos citados nas cópias do banco: a miniatura da arte tem o mesmo nome dela."""
    names: set[str] = set()
    for copy in copies:
        with closing(sqlite3.connect(copy)) as conn:
            for query in ("SELECT file_path FROM sponsors", "SELECT logo_path FROM sponsors",
                          "SELECT file_path FROM arts"):
                names.update(Path(path).stem for (path,) in conn.execute(query) if path)
    return names


# ------------------------------------------------------------------ serviço
class BackupService:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._tasks = BackgroundTasks()
        self._task: asyncio.Task | None = None
        self._cancel = threading.Event()
        self._tried_at: float | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    # ---------------------------------------------------------- situação
    def _folders(self) -> list[FolderStatus]:
        """As pastas configuradas agora, com o resultado da última cópia em cada uma."""
        stored = {}
        for raw in settings_store.get_raw(KEY_BACKUP) or []:
            item = FolderStatus.model_validate(raw)
            stored[item.pasta] = item
        roots = [primary_root(self._settings)]
        second = settings_store.system().copia_segunda_pasta
        if second:
            roots.append(second_root(second))
        return [stored.get(str(root)) or FolderStatus(pasta=str(root)) for root in roots]

    def status(self) -> dict[str, Any]:
        folders = self._folders()
        times = [f.ultima for f in folders]
        last = None if None in times else min(times)  # a última vez em que todas as pastas ficaram em dia
        failed = [f for f in folders if f.erro]
        alert = None
        if failed:
            situation = "falhou"
            alert = "a última tentativa falhou. " + " ".join(f"{f.pasta}: {f.erro}." for f in failed)
        elif last is None:
            situation = "nenhuma"
        elif now_utc() - last > LATE:
            situation, alert = "atrasada", f"a última foi em {fmt_local(last, '%d/%m/%Y %H:%M')}."
        else:
            situation = "em_dia"
        return {"situacao": situation, "ultima": last.isoformat(timespec="seconds") if last else None,
                "alerta": alert, "em_andamento": self.running}

    def is_due(self, now: datetime | None = None) -> bool:
        if self.running or (self._tried_at is not None and time.monotonic() - self._tried_at < RETRY_S):
            return False
        now = now or now_local()
        turn = now.replace(hour=RUN_HOUR, minute=0, second=0, microsecond=0)
        if now < turn:
            turn -= timedelta(days=1)
        # uma cópia "no futuro" é de quando o relógio do PC estava adiantado: esperar por ela deixaria dias sem cópia
        return any(f.ultima is None or not turn <= to_local(f.ultima) <= now for f in self._folders())

    # ---------------------------------------------------------- execução
    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=CHECK_S)
            except TimeoutError:
                try:
                    if self.is_due():
                        self.start()
                except Exception:  # noqa: BLE001
                    log.exception("Falha ao iniciar a cópia de segurança do dia")

    def start(self) -> asyncio.Task:
        if not self.running:
            self._tried_at = time.monotonic()
            self._cancel.clear()
            self._task = self._tasks.spawn(self._run(), "copia-de-seguranca")
        return self._task

    async def run_now(self, wait_s: float = 10.0) -> str:
        """Botão do painel: devolve o resultado, ou avisa que continua se for demorar."""
        task = self.start()
        await asyncio.wait({task}, timeout=wait_s)
        if not task.done():
            return "Cópia em andamento. O resultado aparece na tela Sistema."
        if task.cancelled() or task.exception():  # com o disco cheio, nem o resultado dá para guardar
            raise BackupError("A cópia de segurança não chegou ao fim. Veja se o disco do sistema tem espaço livre "
                              "e tente de novo.")
        if alert := self.status()["alerta"]:
            raise BackupError(f"Cópia de segurança: {alert}")
        return "Cópia de segurança feita."

    async def stop(self) -> None:
        self._cancel.set()
        if self.running:
            await asyncio.wait({self._task}, timeout=5)

    async def _run(self) -> None:
        done: dict[str, FolderStatus] = {}
        # a lista é lida de novo a cada pasta: a segunda pode ser escolhida com a cópia já andando
        while folder := next((f for f in self._folders() if f.pasta not in done), None):
            try:
                await asyncio.to_thread(self._copy, folder, second=bool(done))
            except _Cancelled:
                return
            done[folder.pasta] = folder
        settings_store.set_raw(KEY_BACKUP, [f.model_dump(mode="json") for f in done.values()])

    def _copy(self, folder: FolderStatus, *, second: bool) -> None:
        root, database = Path(folder.pasta), database_file(self._settings)
        try:
            self._copy_to(root, database)
            folder.ultima, folder.erro = now_utc(), ""
            folder.mesmo_disco = second and root.stat().st_dev == database.stat().st_dev
            log.info("Cópia de segurança feita em %s", root)
        except (OSError, sqlite3.Error, BackupError) as exc:
            folder.erro = reason(exc)
            log.error("Cópia de segurança falhou em %s: %s", root, exc)

    def _copy_to(self, root: Path, database: Path) -> None:
        copies = save_database(database, root)
        self._write_readme(root)
        self._mirror(self._settings.media_dir, root / "midia", copies)

    def _write_readme(self, root: Path) -> None:
        path = root / "LEIA-ME.txt"
        text = README_TEXT.format(app=REPO_DIR)
        if not path.is_file() or path.read_text(encoding="utf-8-sig") != text:
            path.write_text(text, encoding="utf-8-sig")

    def _mirror(self, source: Path, target: Path, copies: list[Path]) -> None:
        """Copia só o que é novo ou mudou. O que saiu do sistema fica enquanto alguma cópia do banco ainda citar."""
        for leftover in target.rglob(f"*{PARTIAL}"):
            leftover.unlink()
        current, saved = media_files(source), media_files(target)
        failures: list[tuple[Path, Exception]] = []
        for relative, info in current.items():
            old = saved.get(relative)
            # 2 s de folga: é a precisão da hora dos arquivos em pendrive (FAT)
            if old and old.st_size == info.st_size and abs(old.st_mtime - info.st_mtime) <= 2:
                continue
            try:
                self._copy_file(source / relative, target / relative, info.st_size)
            except (OSError, BackupError) as exc:
                if (source / relative).exists():
                    failures.append((relative, exc))
        gone = [relative for relative in saved if relative not in current]
        if gone:
            try:
                in_use = _names_in_use(copies)
            except sqlite3.Error as exc:
                log.warning("Mídias antigas não foram limpas da cópia: %s", exc)
            else:
                for relative in gone:
                    if relative.stem not in in_use:
                        (target / relative).unlink(missing_ok=True)
        if failures:
            relative, exc = failures[0]
            raise BackupError(f"{len(failures)} arquivo(s) de mídia não copiados, como {relative.name}: {reason(exc)}")

    def _copy_file(self, source: Path, target: Path, size: int) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + PARTIAL)
        try:
            try:
                os.link(source, partial)  # mesmo disco: não ocupa espaço e protege de exclusão
            except OSError:
                require_room(target.parent, size)
                with source.open("rb") as reader, partial.open("wb") as writer:
                    while chunk := reader.read(CHUNK):
                        if self._cancel.wait(len(chunk) / COPY_RATE):
                            raise _Cancelled from None
                        writer.write(chunk)
                    writer.flush()
                    os.fsync(writer.fileno())  # sem isto, puxar o pendrive deixaria um arquivo pela metade
                shutil.copystat(source, partial)
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)

    # ---------------------------------------------------------- segunda pasta
    def check_second(self, text: str) -> str:
        """Confere a segunda pasta (cria se precisar e testa a gravação) antes de guardar na configuração."""
        folder = Path(text)
        if not folder.is_absolute():
            raise BackupError(r"Use o caminho completo da pasta, com a letra do disco. Exemplo: E:\Copia")
        for own in (self._settings.data_dir.resolve(), self._settings.media_dir.resolve()):
            if own in (folder.resolve(), *folder.resolve().parents):
                raise BackupError("Escolha uma pasta fora das pastas do próprio sistema.")
        root = second_root(text)
        probe = root / f"teste{PARTIAL}"
        try:
            root.mkdir(parents=True, exist_ok=True)
            probe.write_bytes(b"ok")
            probe.unlink()
        except OSError as exc:
            raise BackupError(f"Não consegui gravar em {folder}: {reason(exc)}.") from exc
        return str(folder)

    def folders(self) -> list[FolderStatus]:
        return self._folders()


README_TEXT = """\
CÓPIA DE SEGURANÇA DO OBS AGENTE (Rádio 93 FM / Hits Prime)

  banco   uma cópia do banco de dados por dia: usuários, patrocinadores, configurações e o histórico de exibições
  midia   artes, vídeos e logos dos patrocinadores

COMO TRAZER O SISTEMA DE VOLTA

1. Em um PC novo, instale o sistema primeiro (siga o README, "Instalar no PC do OBS") e ligue nele o disco desta cópia.
2. Na pasta {app}\\scripts, clique com o botão direito em restaurar.ps1 e escolha
   "Executar com o PowerShell". Ele acha as cópias, pergunta de qual pasta e de qual dia, e faz o resto.

NÃO ESTÃO AQUI:
  - a senha do OBS: o restaurar.ps1 oferece ler de novo a do OBS do PC;
  - o arquivo .env (endereço público, porta) e a chave secreta: o instalador cria de novo;
  - as cenas do OBS: no OBS, use o menu Coleção de cenas > Exportar coleção de cenas e guarde o arquivo junto
    desta pasta.

Quem tem esta pasta tem os dados do sistema. As senhas dos usuários não aparecem (só um código que não dá para
desfazer). Guarde em lugar seu.
"""
