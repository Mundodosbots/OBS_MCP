"""Cópia de segurança: o que entra, o que nunca entra, rotação, falhas visíveis e a volta."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app import backup, settings_store
from app.backup import BackupError, BackupService, FolderStatus
from app.config import REPO_DIR
from app.db.migrate import needs_upgrade
from app.db.models import Art, Sponsor
from app.db.session import db_session, get_engine, init_engine
from app.restore import restore
from app.settings_store import (
    KEY_AUTOMATION,
    KEY_ENGINE_STATE,
    KEY_INSERTION,
    KEY_SYSTEM,
    AutomationConfig,
    SystemConfig,
)
from app.timeutil import local_tz, now_utc
from tests.conftest import make_user

SENHA_GUARDADA = "senha-do-obs-que-nao-pode-sair"


def write(path: Path, content: bytes = b"conteudo") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def with_media(settings) -> dict[str, Path]:
    """Um patrocinador com vídeo e logo e uma arte com miniatura, no banco e no disco."""
    media = settings.media_dir
    files = {
        "video": write(media / "patrocinadores" / "PAT - mercado 20261224.mp4", b"video"),
        "logo": write(media / "patrocinadores" / "logos" / "mercado-20261224.png", b"logo"),
        "arte": write(media / "artes" / "natal-1-abc.png", b"arte"),
        "miniatura": write(media / "artes" / "miniaturas" / "natal-1-abc.jpg", b"mini"),
    }
    with db_session() as session:
        session.add(Sponsor(name="Mercado Exemplo", slug="mercado", material_type="arquivo",
                            file_path=str(files["video"]), file_kind="video", logo_path=str(files["logo"])))
        session.add(Art(name="Natal", kind="imagem", origin="criada", file_path=str(files["arte"])))
    return files


def names(folder: Path) -> set[str]:
    return {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}


def query(database: Path, sql: str) -> list[tuple]:
    with closing(sqlite3.connect(database)) as conn, conn:
        return conn.execute(sql).fetchall()


def other_disk(monkeypatch) -> None:
    """Entre discos diferentes não existe hard link: o arquivo é copiado de verdade."""
    def no_link(*_args):
        raise OSError("disco diferente")

    monkeypatch.setattr(backup.os, "link", no_link)


# ------------------------------------------------------------------ o que entra
def test_copia_consistente_com_o_sistema_gravando(env):
    stop = threading.Event()

    def keep_writing():
        number = 0
        while not stop.is_set():
            number += 1
            with db_session() as session:  # sempre aos pares, na mesma transação
                session.add(Sponsor(name="A", slug=f"a-{number}"))
                session.add(Sponsor(name="B", slug=f"b-{number}"))

    writer = threading.Thread(target=keep_writing)
    writer.start()
    try:
        counts = []
        for i in range(5):
            time.sleep(0.05)
            [copy, *_] = backup.save_database(backup.database_file(env), env.data_dir / f"copia{i}")
            [(total, pairs)] = query(copy, "SELECT count(*), count(DISTINCT substr(slug, 3)) FROM sponsors")
            assert total == pairs * 2
            assert names(copy.parent) == {copy.name}
            assert copy.read_bytes()[18:20] == b"\x01\x01"  # fora do modo WAL: um arquivo só, abre em qualquer lugar
            counts.append(total)
    finally:
        stop.set()
        writer.join()
    assert counts[-1] > counts[0]


async def test_banco_e_midias_entram_nas_duas_pastas(env, tmp_path, monkeypatch):
    other_disk(monkeypatch)
    with_media(env)
    write(env.media_dir / "noticias" / "noticia_1.jpg")
    settings_store.save(KEY_SYSTEM, SystemConfig(copia_segunda_pasta=str(tmp_path / "pendrive")))
    service = BackupService(env)
    await service.start()
    status = service.status()
    assert status["situacao"] == "em_dia" and status["alerta"] is None
    assert datetime.fromisoformat(status["ultima"]) > now_utc() - timedelta(minutes=1)
    for root in (env.data_dir / "copias", tmp_path / "pendrive" / "copia-obs-agente"):
        assert names(root / "midia") == {
            "patrocinadores/PAT - mercado 20261224.mp4", "patrocinadores/logos/mercado-20261224.png",
            "artes/natal-1-abc.png", "artes/miniaturas/natal-1-abc.jpg"}
        assert (root / "midia" / "artes" / "natal-1-abc.png").read_bytes() == b"arte"
        [copy] = backup.database_copies(root)
        assert query(copy, "SELECT name FROM sponsors") == [("Mercado Exemplo",)]
        assert f"{REPO_DIR}, dê dois cliques em RESTAURAR" in (root / "LEIA-ME.txt").read_text(encoding="utf-8-sig")


async def test_segunda_pasta_escolhida_com_a_copia_andando_entra_nela(env, tmp_path, monkeypatch):
    service, copy_to = BackupService(env), BackupService._copy_to

    def choose_meanwhile(self, root, database):
        copy_to(self, root, database)
        settings_store.save(KEY_SYSTEM, SystemConfig(copia_segunda_pasta=str(tmp_path / "pendrive")))

    monkeypatch.setattr(BackupService, "_copy_to", choose_meanwhile)
    service.start()
    assert await service.run_now() == "Cópia de segurança feita."
    assert backup.database_copies(tmp_path / "pendrive" / "copia-obs-agente")
    assert service.status()["situacao"] == "em_dia"


async def test_env_chave_secreta_e_senha_do_obs_nunca_entram(env, tmp_path):
    secret = "segredo-que-nao-pode-sair-daqui"
    write(env.data_dir / "secret_key", secret.encode())
    write(tmp_path / ".env", f"SECRET_KEY={secret}".encode())
    with_media(env)
    second = str(tmp_path / "pendrive")
    # a senha antiga, já trocada, também não pode sobrar em pedaços livres do arquivo
    settings_store.save(KEY_SYSTEM, SystemConfig(obs_password=SENHA_GUARDADA * 40, copia_segunda_pasta=second))
    settings_store.save(KEY_SYSTEM, SystemConfig(obs_password=SENHA_GUARDADA, obs_port=4466, copia_segunda_pasta=second))
    await BackupService(env).start()
    for root in (env.data_dir / "copias", tmp_path / "pendrive"):
        copied = [p for p in root.rglob("*") if p.is_file()]
        assert copied
        for path in copied:
            content = path.read_bytes()
            assert path.name not in (".env", "secret_key")
            assert secret.encode() not in content and SENHA_GUARDADA.encode() not in content
    [copy] = backup.database_copies(env.data_dir / "copias")
    [(kept,)] = query(copy, "SELECT json_extract(value, '$.obs_port') FROM settings WHERE key = 'sistema'")
    assert kept == 4466
    settings_store.clear_cache()
    assert settings_store.system().obs_password == SENHA_GUARDADA  # o banco em uso continua com ela


async def test_so_copia_o_que_e_novo(env, monkeypatch):
    other_disk(monkeypatch)
    with_media(env)
    copied = []
    original = BackupService._copy_file
    monkeypatch.setattr(BackupService, "_copy_file",
                        lambda self, source, *rest: (copied.append(source.name), original(self, source, *rest)))
    service = BackupService(env)
    await service.start()
    assert len(copied) == 4
    copied.clear()
    write(env.media_dir / "artes" / "pascoa-2-def.png", b"nova")
    write(env.media_dir / "artes" / "natal-1-abc.png", b"arte trocada")
    await service.start()
    assert sorted(copied) == ["natal-1-abc.png", "pascoa-2-def.png"]
    assert (env.data_dir / "copias" / "midia" / "artes" / "natal-1-abc.png").read_bytes() == b"arte trocada"


async def test_no_mesmo_disco_a_midia_nao_ocupa_espaco_em_dobro(env):
    files = with_media(env)
    await BackupService(env).start()
    saved = env.data_dir / "copias" / "midia" / "patrocinadores" / files["video"].name
    assert os.path.samefile(saved, files["video"])
    files["video"].unlink()  # e continua protegendo de exclusão
    assert saved.read_bytes() == b"video"


async def test_arte_excluida_sai_so_quando_nenhuma_copia_cita(env, monkeypatch):
    monkeypatch.setattr(backup, "KEEP_RECENT", 1)
    monkeypatch.setattr(backup, "KEEP_DAYS", 1)
    files = with_media(env)
    write(env.media_dir / "imagens" / "img_1.jpg")
    service = BackupService(env)
    await service.start()
    media = env.data_dir / "copias" / "midia"
    write(media / "artes" / "pela-metade.png.parcial")
    # o arquivo some do disco, mas a cópia do banco que ficou ainda cita a arte: não pode sair
    for name in ("arte", "miniatura"):
        files[name].unlink()
    (env.media_dir / "imagens" / "img_1.jpg").unlink()
    time.sleep(1.1)  # o nome da cópia tem precisão de segundo
    await service.start()
    assert {"artes/natal-1-abc.png", "artes/miniaturas/natal-1-abc.jpg"} <= names(media)
    assert not {"imagens/img_1.jpg", "artes/pela-metade.png.parcial"} & names(media)
    with db_session() as session:
        session.query(Art).delete()
    time.sleep(1.1)
    await service.start()
    assert names(media) == {"patrocinadores/PAT - mercado 20261224.mp4", "patrocinadores/logos/mercado-20261224.png"}


def test_ficam_as_ultimas_e_uma_por_dia(env):
    root = env.data_dir / "copias"
    today = datetime.now(local_tz())
    days = [f"{today - timedelta(days=n):%Y-%m-%d}" for n in range(20)]
    for day in days[1:]:
        for hour in ("030000", "110000"):
            write(root / "banco" / f"obs_agente_{day}_{hour}.db")
    write(root / "banco" / "anotacao da equipe.db")
    kept = backup.save_database(backup.database_file(env), root)
    assert [p.name[11:21] for p in kept] == [days[0], days[1], days[1], days[2], days[2], *days[3:14]]
    assert all(p.name.endswith("_110000.db") for p in kept[5:])  # de cada dia, a última
    assert names(root / "banco") == {p.name for p in kept} | {"anotacao da equipe.db"}


# ------------------------------------------------------------------ falhas
def test_banco_estragado_nao_vira_copia(env):
    root = env.data_dir / "copias"
    old = write(root / "banco" / "obs_agente_2026-01-01_030000.db")
    with db_session() as session:
        session.add_all([Sponsor(name=f"Exemplo {n}", slug=f"exemplo-{n}") for n in range(300)])
    get_engine().dispose()
    database = backup.database_file(env)
    query(database, "PRAGMA wal_checkpoint(TRUNCATE)")
    [(page,)] = query(database, "SELECT rootpage FROM sqlite_master WHERE name = 'ix_sponsors_slug'")
    [(size,)] = query(database, "PRAGMA page_size")
    with database.open("r+b") as f:
        f.seek((page - 1) * size)
        f.write(b"\xff" * size)
    with pytest.raises((BackupError, sqlite3.DatabaseError)) as exc:
        backup.save_database(database, root)
    assert "com defeito" in backup.reason(exc.value)
    assert names(root / "banco") == {old.name}  # a cópia boa continua lá, e nada pela metade


async def test_uma_midia_com_problema_nao_impede_as_outras(env, monkeypatch):
    with_media(env)
    original = BackupService._copy_file

    def copy_file(self, source, *rest):
        if source.suffix == ".mp4":
            raise PermissionError(13, "em uso")
        original(self, source, *rest)

    monkeypatch.setattr(BackupService, "_copy_file", copy_file)
    service = BackupService(env)
    await service.start()
    status = service.status()
    assert status["situacao"] == "falhou"
    assert "PAT - mercado 20261224.mp4" in status["alerta"] and "em uso" in status["alerta"]
    assert "artes/natal-1-abc.png" in names(env.data_dir / "copias" / "midia")


async def test_nao_enche_o_disco(env, monkeypatch):
    monkeypatch.setattr(backup, "MIN_FREE", 1 << 60)
    service = BackupService(env)
    await service.start()
    assert "quase cheio" in service.status()["alerta"]
    assert not backup.database_copies(env.data_dir / "copias")


@pytest.mark.parametrize("copy_fails", [True, False])
async def test_sem_lugar_nem_para_guardar_o_resultado_nao_diz_feita(env, monkeypatch, copy_fails):
    service = BackupService(env)
    assert await service.run_now() == "Cópia de segurança feita."

    def full(*_args) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    if copy_fails:
        monkeypatch.setattr(service, "_copy_to", full)
    monkeypatch.setattr(settings_store, "set_raw", full)
    with pytest.raises(BackupError, match="não chegou ao fim"):
        await service.run_now()


async def test_parar_o_servico_no_meio_nao_espera_nem_deixa_resto(env, monkeypatch):
    other_disk(monkeypatch)
    monkeypatch.setattr(backup, "CHUNK", 1024)
    monkeypatch.setattr(backup, "COPY_RATE", 1024)  # levaria 100 s
    write(env.media_dir / "patrocinadores" / "grande.mp4", b"x" * 100 * 1024)
    service = BackupService(env)
    task = service.start()
    media = env.data_dir / "copias" / "midia" / "patrocinadores"
    async with asyncio.timeout(10):
        while not (media / "grande.mp4.parcial").exists():
            await asyncio.sleep(0.02)
    assert service.running
    started = time.monotonic()
    await service.stop()
    assert task.done() and time.monotonic() - started < 3
    assert names(media) == set()
    assert service.status()["situacao"] == "nenhuma"  # não conta como feita nem como falha


# ------------------------------------------------------------------ horário
@pytest.mark.parametrize(("last", "now", "due"), [
    (None, "24 10:00", True),
    ("24 03:05", "24 10:00", False),
    ("23 03:05", "24 02:59", False),
    ("23 03:05", "24 03:00", True),
    ("22 09:00", "24 07:30", True),  # PC desligado de madrugada: sai quando ligar
    ("23 15:00", "24 02:00", False),  # feita pelo botão à tarde
    ("24 02:50", "24 03:01", True),
    ("28 03:05", "24 10:00", True),  # feita com o relógio do PC adiantado: não vale
])
def test_uma_copia_por_dia_na_primeira_chance_depois_das_3h(env, last, now, due):
    def when(text: str) -> datetime:
        return datetime.strptime(f"2026-12-{text}", "%Y-%m-%d %H:%M").replace(tzinfo=local_tz())

    status = FolderStatus(pasta=str(env.data_dir / "copias"), ultima=when(last) if last else None)
    settings_store.set_raw(backup.KEY_BACKUP, [status.model_dump(mode="json")])
    assert BackupService(env).is_due(when(now)) is due


async def test_depois_de_falhar_so_tenta_de_novo_uma_hora_depois(env, monkeypatch):
    monkeypatch.setattr(backup, "MIN_FREE", 1 << 60)
    service = BackupService(env)
    assert service.is_due()
    await service.start()
    assert not service.is_due()
    now = time.monotonic()
    monkeypatch.setattr(backup.time, "monotonic", lambda: now + backup.RETRY_S + 1)
    assert service.is_due()


async def test_a_copia_do_dia_sai_sozinha(env, monkeypatch):
    monkeypatch.setattr(backup, "CHECK_S", 0.02)
    service, stop = BackupService(env), asyncio.Event()
    loop = asyncio.create_task(service.run_forever(stop))
    async with asyncio.timeout(10):
        while service.status()["situacao"] != "em_dia":
            await asyncio.sleep(0.02)
    await asyncio.sleep(0.1)
    stop.set()
    await loop
    assert len(backup.database_copies(env.data_dir / "copias")) == 1


def test_copia_atrasada_avisa(env):
    old = FolderStatus(pasta=str(env.data_dir / "copias"), ultima=now_utc() - timedelta(days=3))
    settings_store.set_raw(backup.KEY_BACKUP, [old.model_dump(mode="json")])
    status = BackupService(env).status()
    assert status["situacao"] == "atrasada" and "a última foi em" in status["alerta"]


# ------------------------------------------------------------------ a volta
@pytest.fixture
async def flash_drive(env, tmp_path):
    """Cópia feita por uma instalação com usuário, patrocinador, arte e uma inserção no ar."""
    with_media(env)
    make_user("diretora", "superadmin")
    image = write(env.media_dir / "padrao.jpg", b"padrao")
    settings_store.save(KEY_AUTOMATION, AutomationConfig(noticia_imagem_padrao=str(image)))
    settings_store.set_raw(KEY_ENGINE_STATE, {"modo": "LIGADO"})
    settings_store.set_raw(KEY_INSERTION, {"camera": "x"})
    settings_store.save(KEY_SYSTEM, SystemConfig(copia_segunda_pasta=str(tmp_path / "pendrive")))
    await BackupService(env).start()
    get_engine().dispose()
    return tmp_path / "pendrive"


async def test_volta_um_dia_e_guarda_o_banco_atual(flash_drive, env):
    [copy] = backup.database_copies(flash_drive / "copia-obs-agente")
    with db_session() as session:
        session.query(Sponsor).delete()
    get_engine().dispose()
    summary = "\n".join(restore(env, str(copy)))
    assert query(backup.database_file(env), "SELECT name FROM sponsors") == [("Mercado Exemplo",)]
    assert "1 usuário(s), 1 patrocinador(es)" in summary
    [aside] = env.data_dir.glob("*antes-de-restaurar*")
    assert str(aside) in summary
    assert query(aside, "SELECT count(*) FROM sponsors") == [(0,)]


async def test_a_situacao_do_dia_da_copia_nao_volta(flash_drive, env):
    """O modo automático volta desligado, sem inserção para desfazer, e a próxima cópia sai logo."""
    restore(env, str(flash_drive))
    keys = {key for (key,) in query(backup.database_file(env), "SELECT key FROM settings")}
    assert keys == {KEY_AUTOMATION, KEY_SYSTEM}


async def test_nao_restaura_com_o_sistema_rodando(flash_drive, env):
    before = backup.database_file(env).read_bytes()
    with closing(sqlite3.connect(backup.database_file(env))) as in_use:
        in_use.execute("SELECT count(*) FROM users").fetchall()
        with pytest.raises(BackupError, match="Pare o serviço"):
            restore(env, str(flash_drive))
    assert backup.database_file(env).read_bytes() == before
    assert not list(env.data_dir.glob("*antes-de-restaurar*"))


@pytest.mark.parametrize(("damage", "message"), [
    (lambda path: path.write_bytes(b"x" * 5000), "não dá para usar"),
    (lambda path: query(path, "UPDATE alembic_version SET version_num = '9999'"), "versão mais nova"),
    (lambda path: query(path, "DROP TABLE users"), "não dá para usar"),
], ids=["estragada", "versao-mais-nova", "outro-banco"])
async def test_copia_que_nao_serve_nao_troca_o_banco(flash_drive, env, damage, message):
    [copy] = backup.database_copies(flash_drive / "copia-obs-agente")
    damage(copy)
    with pytest.raises(BackupError, match=message):
        restore(env, str(flash_drive))
    assert query(backup.database_file(env), "SELECT name FROM sponsors") == [("Mercado Exemplo",)]
    assert not [p for p in env.data_dir.iterdir() if p.name.endswith(".parcial") or "antes-de" in p.name]


# ---------------------------------------------------------- troca de versão
def test_guarda_o_banco_antes_de_atualizar(env, monkeypatch):
    done = []
    monkeypatch.setattr(backup, "upgrade_to_head", done.append)
    backup.upgrade_database(env)  # em dia: nada para guardar
    assert not backup.database_copies(env.data_dir / "copias")
    monkeypatch.setattr(backup, "needs_upgrade", lambda url: True)
    backup.upgrade_database(env)
    assert len(backup.database_copies(env.data_dir / "copias")) == 1 and len(done) == 2


def test_banco_novo_nao_conta_como_atrasado(env, tmp_path):
    assert not needs_upgrade(f"sqlite:///{(tmp_path / 'novo.db').as_posix()}")
    assert not needs_upgrade(env.effective_database_url)
    query(backup.database_file(env), "UPDATE alembic_version SET version_num = '0000'")
    assert needs_upgrade(env.effective_database_url)
    init_engine(env.effective_database_url)
