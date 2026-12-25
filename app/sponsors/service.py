"""Patrocinadores: cadastro, rodízio e arquivos enviados (funções puras, sem HTTP e sem OBS)."""

from __future__ import annotations

import asyncio
import re
import shutil
import unicodedata
from collections.abc import Collection
from datetime import date, timedelta
from pathlib import Path
from typing import BinaryIO

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.backup import reason
from app.db.models import Sponsor
from app.db.session import db_session
from app.news.images import TARGET_SIZE, ImageError, convert
from app.timeutil import now_local, now_utc

VIDEO_EXT = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".mxf", ".m4v", ".webm"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp"}
MATERIAL_TYPES = {"arquivo": "Arquivo enviado (vídeo ou imagem)", "card": "Card animado (nome, frase, contatos e logo)",
                  "cena": "Cena que já existe no OBS"}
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


def eligible_sponsors(day: date | None = None) -> list[Sponsor]:
    day, now = day or now_local().date(), now_utc()
    with db_session() as session:
        rows = session.scalars(
            select(Sponsor).where(
                Sponsor.active.is_(True),
                or_(Sponsor.valid_from.is_(None), Sponsor.valid_from <= day),
                or_(Sponsor.valid_until.is_(None), Sponsor.valid_until >= day),
                # Sem arquivo ainda não há o que exibir: fica fora do rodízio até a arte chegar.
                or_(Sponsor.material_type != "arquivo", Sponsor.file_path != ""),
                or_(Sponsor.aside_until.is_(None), Sponsor.aside_until <= now, Sponsor.aside_until > now + ASIDE),
            )
        )
        return list(rows)


def next_in_rotation(day: date | None = None, *, skip: Collection[int] = ()) -> Sponsor | None:
    """Rodízio: o patrocinador elegível exibido há mais tempo (nunca exibido vem primeiro), menos os de `skip` (ids). Uma
    exibição "no futuro" é de quando o relógio do PC estava adiantado: não conta."""
    now = now_utc()
    return min((s for s in eligible_sponsors(day) if s.id not in skip), default=None, key=lambda s: (
        s.last_shown_at.timestamp() if s.last_shown_at and s.last_shown_at <= now else 0.0, s.id))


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
    name = (data.get("name") or "").strip()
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
    }


def _parse_date(value) -> date | None:  # noqa: ANN001
    if value in (None, ""):
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise SponsorError(f"Data inválida: {value} (use AAAA-MM-DD)") from exc


def create_sponsor(data: dict) -> Sponsor:
    fields = validate_fields(data)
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
        }
        merged.update({k: v for k, v in data.items() if v is not None or k in ("duration_s", "valid_from", "valid_until")})
        fields = validate_fields(merged)
        if fields["name"] != sponsor.name:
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
