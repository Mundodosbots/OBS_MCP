"""Patrocinadores: cadastro, rodízio e arquivos enviados (funções puras, sem HTTP e sem OBS)."""

from __future__ import annotations

import asyncio
import re
import shutil
import unicodedata
from collections.abc import Collection
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import BinaryIO

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.backup import reason
from app.db.models import Sponsor
from app.db.session import db_session
from app.news.images import TARGET_SIZE, ImageError, convert
from app.obs.resolver import fold
from app.programs import service as programs
from app.timeutil import now_local, now_utc

VIDEO_EXT = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".mxf", ".m4v", ".webm"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp"}
MATERIAL_TYPES = {"arquivo": "Arquivo enviado (vídeo ou imagem)", "card": "Card animado (nome, frase, contatos e logo)",
                  "cena": "Cena que já existe no OBS"}
LEVELS = {"master": "Master (cards grandes)", "apoio": "Apoio (cards pequenos)"}
CAN_BE_EMPTY = ("duration_s", "valid_from", "valid_until", "gap_min")  # campos em que "vazio" também é uma mudança
ASIDE = timedelta(hours=1)  # quanto tempo um material com defeito fica fora do rodízio
MAX_IMAGE_BYTES = 50 * 1024 * 1024


class SponsorError(ValueError):
    pass


def slugify(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = "".join(c for c in normalized if not unicodedata.combining(c))
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_text).strip("-").lower()
    return slug[:80] or "patrocinador"


def unique_slug(name: str, current_id: int | None = None) -> str:
    base = slugify(name)
    slug = base
    n = 2
    with db_session() as session:
        while True:
            existing = session.scalar(select(Sponsor).where(Sponsor.slug == slug))
            if existing is None or existing.id == current_id:
                return slug
            slug = f"{base}-{n}"
            n += 1


def list_sponsors(active_only: bool = False) -> list[Sponsor]:
    with db_session() as session:
        query = select(Sponsor).order_by(Sponsor.active.desc(), Sponsor.name)
        if active_only:
            query = query.where(Sponsor.active.is_(True))
        return list(session.scalars(query))


def _existing(session: Session, sponsor_id: int) -> Sponsor:
    sponsor = session.get(Sponsor, sponsor_id)
    if sponsor is None:
        raise SponsorError("Patrocinador não encontrado.")
    return sponsor


def get_sponsor(sponsor_id: int) -> Sponsor | None:
    with db_session() as session:
        return session.get(Sponsor, sponsor_id)


def is_valid_on(sponsor: Sponsor, day: date) -> bool:
    if not sponsor.active:
        return False
    if sponsor.valid_from and day < sponsor.valid_from:
        return False
    return not (sponsor.valid_until and day > sponsor.valid_until)


def in_program(sponsor: Sponsor, program_id: int | None) -> bool:
    """Pode aparecer neste programa? Sem programa marcado no cadastro, aparece em todos."""
    return not sponsor.program_ids or program_id in sponsor.program_ids


def _full_screen(day: date | None, now: datetime | None) -> list[Sponsor]:
    """Quem entra em tela cheia no programa de agora, com ou sem material pronto."""
    program = programs.current(now).program
    day = day or now_local().date()
    return [s for s in list_sponsors(active_only=True)
            if s.on_full and is_valid_on(s, day) and in_program(s, program.id if program else None)]


def eligible_sponsors(day: date | None = None, *, now: datetime | None = None) -> list[Sponsor]:
    """Os que podem ir ao ar agora. Sem arquivo ainda não há o que exibir: fica de fora até a arte chegar."""
    clock = now_utc()
    return [s for s in _full_screen(day, now) if (s.material_type != "arquivo" or s.file_path)
            and not (s.aside_until and clock < s.aside_until <= clock + ASIDE)]


def next_in_rotation(day: date | None = None, *, skip: Collection[int] = (), now: datetime | None = None) -> Sponsor | None:
    """Rodízio: o patrocinador elegível exibido há mais tempo (nunca exibido vem primeiro), menos os de `skip` (ids) e os que
    têm intervalo próprio. Uma exibição "no futuro" é de quando o relógio do PC estava adiantado: não conta."""
    clock = now_utc()
    return min((s for s in eligible_sponsors(day, now=now) if s.id not in skip and not s.gap_min), default=None, key=lambda s: (
        s.last_shown_at.timestamp() if s.last_shown_at and s.last_shown_at <= clock else 0.0, s.id))


def with_own_interval(now: datetime | None = None) -> list[Sponsor]:
    """Os que aparecem de tantos em tantos minutos, fora do rodízio."""
    return [s for s in eligible_sponsors(now=now) if s.gap_min]


def rotation_is_empty_on_purpose(now: datetime | None = None) -> bool:
    """Há patrocinador ativo, mas nenhum é do rodízio deste programa: é escolha, e não defeito."""
    return bool(list_sponsors(active_only=True)) and not any(not s.gap_min for s in _full_screen(None, now))


def mark_shown(sponsor_id: int) -> None:
    with db_session() as session:
        sponsor = session.get(Sponsor, sponsor_id)
        if sponsor:
            sponsor.last_shown_at = now_utc()
            sponsor.show_count = (sponsor.show_count or 0) + 1
            _forget_failure(sponsor)


def set_aside(sponsor_id: int, reason: str) -> None:
    """Material com defeito: sai do rodízio por um tempo, para os outros passarem, e o painel mostra o motivo."""
    with db_session() as session:
        sponsor = session.get(Sponsor, sponsor_id)
        if sponsor:
            sponsor.aside_until = now_utc() + ASIDE
            sponsor.last_failure = reason[:1000]


def _forget_failure(sponsor: Sponsor) -> None:
    sponsor.aside_until = None
    sponsor.last_failure = ""


def try_again(sponsor_id: int) -> Sponsor:
    """Volta para o rodízio agora, sem esperar o tempo de lado acabar."""
    with db_session() as session:
        sponsor = _existing(session, sponsor_id)
        _forget_failure(sponsor)
        return sponsor


def failing_sponsors() -> list[Sponsor]:
    """Ativos cujo material falhou na última tentativa."""
    return [s for s in list_sponsors(active_only=True) if s.last_failure]


def validate_fields(data: dict) -> dict:
    name = " ".join((data.get("name") or "").split())
    if not name:
        raise SponsorError("Informe o nome do patrocinador.")
    material = data.get("material_type") or "arquivo"
    if material not in MATERIAL_TYPES:
        raise SponsorError("Tipo de material inválido.")
    scene_name = (data.get("scene_name") or "").strip()
    if material == "cena" and not scene_name:
        raise SponsorError("Escolha a cena do OBS que é o material deste patrocinador.")
    duration = data.get("duration_s")
    if duration in ("", None):
        duration = None
    else:
        try:
            duration = float(str(duration).replace(",", "."))
        except (TypeError, ValueError) as exc:
            raise SponsorError("Duração inválida.") from exc
        if not 2 <= duration <= 600:
            raise SponsorError("A duração deve ficar entre 2 e 600 segundos.")
    valid_from = _parse_date(data.get("valid_from"))
    valid_until = _parse_date(data.get("valid_until"))
    if valid_from and valid_until and valid_until < valid_from:
        raise SponsorError("A validade final é anterior à inicial.")
    instagram = (data.get("instagram") or "").strip()
    if instagram and not instagram.startswith("@"):
        instagram = "@" + instagram.lstrip("@")
    return {
        "name": name[:200],
        "phrase": (data.get("phrase") or "").strip()[:300],
        "phone": (data.get("phone") or "").strip()[:60],
        "instagram": instagram[:120],
        "material_type": material,
        "scene_name": scene_name[:300],
        "scene_uuid": (data.get("scene_uuid") or "").strip()[:80],
        "duration_s": duration,
        "active": bool(data.get("active", True)),
        "valid_from": valid_from,
        "valid_until": valid_until,
        "notes": (data.get("notes") or "").strip()[:2000],
        **_where_it_shows(data),
    }


def _where_it_shows(data: dict) -> dict:
    level = data.get("level") or "apoio"
    if level not in LEVELS:
        raise SponsorError("O nível do patrocinador é master ou apoio.")
    gap = data.get("gap_min") or None
    if gap is not None and not (str(gap).isdecimal() and 1 <= int(gap) <= 1440):
        raise SponsorError("O intervalo da tela cheia vai de 1 a 1440 minutos.")
    chosen = sorted({int(number) for number in data.get("program_ids") or []})
    if missing := set(chosen) - {program.id for program in programs.list_programs()}:
        raise SponsorError(f"Programa que não existe: {', '.join(map(str, sorted(missing)))}.")
    on_card, on_full = bool(data.get("on_card", True)), bool(data.get("on_full", True))
    if not (on_card or on_full):
        raise SponsorError("Escolha onde o patrocinador aparece: nos cards das telas, em tela cheia ou nos dois. Para ele não "
                           "aparecer, desative.")
    return {"level": level, "on_card": on_card, "on_full": on_full, "program_ids": chosen, "gap_min": int(gap) if gap else None}


def _parse_date(value) -> date | None:  # noqa: ANN001
    if value in (None, ""):
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise SponsorError(f"Data inválida: {value} (use AAAA-MM-DD)") from exc


def _refuse_twin(name: str, own_id: int | None = None) -> None:
    if twin := next((s for s in list_sponsors() if s.id != own_id and fold(s.name) == fold(name)), None):
        raise SponsorError(f"Já existe o patrocinador '{twin.name}' (id {twin.id}): mude os dados dele em vez de criar outro.")


def create_sponsor(data: dict) -> Sponsor:
    fields = validate_fields(data)
    _refuse_twin(fields["name"])
    fields["slug"] = unique_slug(fields["name"])
    with db_session() as session:
        sponsor = Sponsor(**fields)
        session.add(sponsor)
        session.flush()
        return sponsor


def update_sponsor(sponsor_id: int, data: dict) -> Sponsor:
    with db_session() as session:
        sponsor = _existing(session, sponsor_id)
        merged = {
            "name": sponsor.name, "phrase": sponsor.phrase, "phone": sponsor.phone,
            "instagram": sponsor.instagram, "material_type": sponsor.material_type,
            "scene_name": sponsor.scene_name, "scene_uuid": sponsor.scene_uuid,
            "duration_s": sponsor.duration_s, "active": sponsor.active,
            "valid_from": sponsor.valid_from, "valid_until": sponsor.valid_until, "notes": sponsor.notes,
            "level": sponsor.level, "on_card": sponsor.on_card, "on_full": sponsor.on_full,
            "program_ids": sponsor.program_ids, "gap_min": sponsor.gap_min,
        }
        merged.update({k: v for k, v in data.items() if v is not None or k in CAN_BE_EMPTY})
        fields = validate_fields(merged)
        if fields["name"] != sponsor.name:
            _refuse_twin(fields["name"], sponsor.id)
            sponsor.slug = unique_slug(fields["name"], sponsor.id)
        if fields["scene_name"] != sponsor.scene_name and "scene_uuid" not in data:
            fields["scene_uuid"] = ""
        for key, value in fields.items():
            setattr(sponsor, key, value)
        _forget_failure(sponsor)
        return sponsor


def set_active(sponsor_id: int, active: bool) -> Sponsor:
    with db_session() as session:
        sponsor = _existing(session, sponsor_id)
        sponsor.active = active
        _forget_failure(sponsor)
        return sponsor


def delete_sponsor(sponsor_id: int) -> None:
    with db_session() as session:
        sponsor = session.get(Sponsor, sponsor_id)
        if sponsor is not None:
            session.delete(sponsor)


def _store(content: BinaryIO, dest: Path, image_size: tuple[int, int] | None) -> None:
    """Imagem vira PNG. Vídeo vai direto para o disco, sem passar pela memória, e só ganha o nome quando está inteiro."""
    if not content.read(1):
        raise SponsorError("O arquivo está vazio.")
    content.seek(0)
    if image_size:
        data = content.read(MAX_IMAGE_BYTES + 1)
        if len(data) > MAX_IMAGE_BYTES:
            raise SponsorError(f"Imagem grande demais (máximo {MAX_IMAGE_BYTES // (1024 * 1024)} MB).")
        try:
            convert(data, dest, "PNG", image_size)
        except ImageError as exc:
            raise SponsorError(str(exc)) from exc
        return
    partial = dest.with_name(dest.name + ".parcial")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with partial.open("wb") as out:
            shutil.copyfileobj(content, out, 1024 * 1024)
        partial.replace(dest)
    except OSError as exc:
        raise SponsorError(f"Não consegui guardar o arquivo: {reason(exc)}.") from exc
    finally:
        partial.unlink(missing_ok=True)


async def save_material_file(sponsor_id: int, filename: str, content: BinaryIO, media_dir: Path) -> Sponsor:
    """Vídeo ou imagem em tela cheia: vira `PAT - <slug> <data>.<ext>` em media/patrocinadores."""
    ext = Path(filename or "").suffix.lower()
    if ext not in VIDEO_EXT | IMAGE_EXT:
        raise SponsorError("Formato não suportado. Envie vídeo (mp4, mov...) ou imagem (png, jpg...).")
    image, stamp = ext in IMAGE_EXT, now_local().strftime("%Y%m%d%H%M%S")
    with db_session() as session:
        slug = _existing(session, sponsor_id).slug
    dest = media_dir / "patrocinadores" / f"PAT - {slug} {stamp}{'.png' if image else ext}"
    await asyncio.to_thread(_store, content, dest, TARGET_SIZE if image else None)
    with db_session() as session:
        sponsor = _existing(session, sponsor_id)
        sponsor.file_path = str(dest)
        sponsor.file_kind = "imagem" if image else "video"
        sponsor.material_type = "arquivo"
        _forget_failure(sponsor)
        return sponsor


async def save_logo(sponsor_id: int, filename: str, content: BinaryIO, media_dir: Path) -> Sponsor:
    ext = Path(filename or "").suffix.lower()
    if ext not in IMAGE_EXT:
        raise SponsorError("O logo precisa ser uma imagem (png, jpg...).")
    with db_session() as session:
        slug = _existing(session, sponsor_id).slug
    dest = media_dir / "patrocinadores" / "logos" / f"{slug}-{now_local().strftime('%Y%m%d%H%M%S')}.png"
    await asyncio.to_thread(_store, content, dest, (1200, 1200))
    with db_session() as session:
        sponsor = _existing(session, sponsor_id)
        sponsor.logo_path = str(dest)
        return sponsor
