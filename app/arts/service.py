"""Biblioteca de artes: fotos, logos e vídeos recebidos, artes criadas pelo agente e o envio para o patrocinador.

O conector do Claude não recebe os arquivos anexados na conversa. Por isso a imagem chega por um
destes caminhos: link de envio (a pessoa abre no celular), endereço público da internet ou tela Artes do painel.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import logging
import re
import secrets
import time
from datetime import timedelta
from pathlib import Path

from PIL import Image, ImageOps
from sqlalchemy import delete, select

from app.arts import render
from app.auth.permissions import Principal
from app.auth.secrets_util import new_token, safe_equals, sha256_hex
from app.auth.users import principal_for_user
from app.config import get_settings
from app.db.models import Art, UploadLink, User
from app.db.session import db_session
from app.net import DownloadError, fetch_public
from app.sponsors import service as sponsors
from app.timeutil import now_local, now_utc
from app.urls import configured_public_url

log = logging.getLogger(__name__)

PERMISSION = "patrocinadores"
MAX_IMAGE_BYTES = 30 * 1024 * 1024
MAX_FILE_BYTES = 95 * 1024 * 1024  # serviços de túnel costumam recusar envios acima de 100 MB
MAX_PIXELS = 60_000_000
MAX_SIDE = 3840
LINK_MINUTES = 60
LINK_MAX_FILES = 10
VIEW_HOURS = 24
ORIGINS = {"enviada": "Enviada", "link": "Baixada de um link", "criada": "Criada pelo agente",
           "ajustada": "Ajustada pelo agente"}
_IMAGE_FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF")
_HEIC_BRANDS = (b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1", b"avif", b"avis")


class ArtError(ValueError):
    """Mensagem amigável (pt-BR)."""


# ------------------------------------------------------------------ arquivos
def _folder() -> Path:
    folder = get_settings().media_dir / "artes"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _new_path(name: str, ext: str) -> Path:
    stamp = now_local().strftime("%Y%m%d%H%M%S")
    return _folder() / f"{sponsors.slugify(name)[:40]}-{stamp}-{secrets.token_hex(3)}{ext}"


def thumb_path(art: Art) -> Path:
    return _folder() / "miniaturas" / f"{Path(art.file_path).stem}.jpg"


def safe_file(path: str | Path) -> Path | None:
    """O arquivo, se existir e estiver dentro da pasta de mídia."""
    resolved = Path(path).resolve()
    if resolved.is_file() and get_settings().media_dir.resolve() in resolved.parents:
        return resolved
    return None


def video_extension(head: bytes) -> str | None:
    """`.mp4`/`.mov` pelo conteúdo do arquivo (o nome informado não conta)."""
    box = head[4:8]
    if box == b"ftyp":
        return ".mov" if head[8:12] == b"qt  " else ".mp4"
    return ".mov" if box in (b"moov", b"mdat", b"wide", b"free", b"skip") else None


def _store_image(data: bytes, name: str) -> tuple[Path, int, int]:
    if len(data) > MAX_IMAGE_BYTES:
        raise ArtError(f"Imagem grande demais (máximo {MAX_IMAGE_BYTES // (1024 * 1024)} MB).")
    try:
        with Image.open(io.BytesIO(data), formats=_IMAGE_FORMATS) as source:
            if source.width * source.height > MAX_PIXELS:
                raise ArtError("Imagem com resolução alta demais.")
            img = ImageOps.exif_transpose(source)
            transparent = "A" in img.getbands() or "transparency" in img.info
            img = img.convert("RGBA" if transparent else "RGB")
    except ArtError:
        raise
    except Exception as exc:  # noqa: BLE001 - o Pillow levanta erros variados com arquivo corrompido
        raise ArtError("Não reconheci o arquivo. Envie imagem PNG, JPG ou WEBP, ou vídeo MP4 ou MOV.") from exc
    if transparent and img.getchannel("A").getextrema() == (255, 255):
        img, transparent = img.convert("RGB"), False
    img.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
    path = _new_path(name, ".png" if transparent else ".jpg")
    if transparent:
        img.save(path, "PNG")
    else:
        img.save(path, "JPEG", quality=93)
    return path, img.width, img.height


def _store(data: bytes, name: str, *, origin: str, principal: Principal, svg: str = "",
           parent_id: int | None = None) -> Art:
    if not data:
        raise ArtError("Arquivo vazio.")
    name = " ".join(name.split())[:200] or "Arte"
    if data[4:8] == b"ftyp" and data[8:12] in _HEIC_BRANDS:
        raise ArtError("Essa foto está em HEIC/AVIF, que não é aceito. Envie em JPG ou PNG "
                       "(no iPhone: Ajustes > Câmera > Formatos > Mais Compatível, ou mande um print da foto).")
    ext = video_extension(data[:12])
    if ext:
        path, width, height, kind = _new_path(name, ext), None, None, "video"
        path.write_bytes(data)
    else:
        (path, width, height), kind = _store_image(data, name), "imagem"
    art = Art(name=name, kind=kind, origin=origin, file_path=str(path), width=width, height=height,
              size_bytes=path.stat().st_size, svg=svg, parent_id=parent_id, created_by=principal.username[:64])
    if kind == "imagem":
        thumb = thumb_path(art)
        thumb.parent.mkdir(parents=True, exist_ok=True)
        thumb.write_bytes(render.preview_jpeg(path, max_width=480, max_bytes=60_000))
    with db_session() as session:
        session.add(art)
        session.flush()
        return art


async def add_file(data: bytes, name: str, *, principal: Principal, origin: str = "enviada") -> Art:
    return await asyncio.to_thread(_store, data, name, origin=origin, principal=principal)


async def add_from_url(url: str, name: str, *, principal: Principal) -> Art:
    try:
        data = await fetch_public(url, max_bytes=MAX_FILE_BYTES)
    except DownloadError as exc:
        raise ArtError(str(exc)) from exc
    return await add_file(data, name, principal=principal, origin="link")


# -------------------------------------------------------------------- consulta
def list_arts(limit: int | None = None, offset: int = 0) -> list[Art]:
    """Das mais novas para as mais antigas."""
    with db_session() as session:
        return list(session.scalars(select(Art).order_by(Art.id.desc()).offset(offset).limit(limit)))


def get_art(art_id: int) -> Art:
    with db_session() as session:
        art = session.get(Art, art_id)
    if art is None:
        raise ArtError(f"Arte {art_id} não existe. Veja as disponíveis em listar_artes.")
    return art


def art_file(art: Art) -> Path:
    path = safe_file(art.file_path)
    if path is None:
        raise ArtError(f"O arquivo da arte {art.id} não está mais no disco.")
    return path


def _image_art(art_id: int) -> tuple[Art, Path]:
    art = get_art(art_id)
    if art.kind != "imagem":
        raise ArtError(f"A arte {art_id} é um vídeo. Escolha uma imagem.")
    return art, art_file(art)


def art_dict(art: Art) -> dict:
    return {
        "id": art.id,
        "nome": art.name,
        "tipo": art.kind,
        "origem": ORIGINS.get(art.origin, art.origin),
        "tamanho": f"{art.width}x{art.height}" if art.width else None,
        "criada_por": art.created_by,
        "criada_em": art.created_at.isoformat(),
        "base": art.parent_id,
    }


def delete_art(art_id: int) -> str:
    art = get_art(art_id)
    with db_session() as session:
        session.execute(delete(Art).where(Art.id == art_id))
    for path in (safe_file(art.file_path), safe_file(thumb_path(art))):
        if path is not None:
            path.unlink(missing_ok=True)
    return f"Arte '{art.name}' excluída. Quem já estava usando continua com a própria cópia."


# --------------------------------------------------------------- criar e ajustar
async def create_from_svg(svg: str, name: str, *, principal: Principal) -> Art:
    def _load(art_id: int) -> tuple[bytes, str]:
        _art, path = _image_art(art_id)
        return path.read_bytes(), "image/png" if path.suffix == ".png" else "image/jpeg"

    def _run() -> Art:
        try:
            png = render.render_svg(render.prepare_svg(svg, _load))
        except render.RenderError as exc:
            raise ArtError(str(exc)) from exc
        return _store(png, name, origin="criada", principal=principal, svg=svg)

    return await asyncio.to_thread(_run)


async def adjust(art_id: int, name: str, *, principal: Principal, **options) -> Art:  # noqa: ANN003
    def _run() -> Art:
        art, path = _image_art(art_id)
        try:
            png = render.adjust_image(path.read_bytes(), **options)
        except render.RenderError as exc:
            raise ArtError(str(exc)) from exc
        return _store(png, name or f"{art.name} (ajustada)", origin="ajustada", principal=principal, parent_id=art.id)

    return await asyncio.to_thread(_run)


async def preview(art: Art) -> bytes | None:
    if art.kind != "imagem":
        return None
    return await asyncio.to_thread(render.preview_jpeg, art_file(art))


# ---------------------------------------------------------------- patrocinador
async def use_in_sponsor(art_id: int, sponsor_id: int, *, as_logo: bool = False, activate: bool = True) -> str:
    """Copia a arte para o patrocinador (tela cheia ou logo do card). Não coloca nada no ar."""
    art = get_art(art_id)
    path = art_file(art)
    media = get_settings().media_dir
    if as_logo and art.kind != "imagem":
        raise ArtError("O logo precisa ser uma imagem.")
    with path.open("rb") as content:
        if as_logo:
            sponsor = await sponsors.save_logo(sponsor_id, path.name, content, media)
            return f"'{art.name}' agora é o logo de '{sponsor.name}'." + (
                "" if sponsor.active else " Ele está desativado: não aparece até ser ativado.")
        sponsor = await sponsors.save_material_file(sponsor_id, path.name, content, media)
    if activate:
        sponsor = sponsors.set_active(sponsor_id, True)
    if not sponsor.on_full:
        status = "Mas ele é só dos cards das telas: para entrar em tela cheia, ligue 'tela cheia' no cadastro"
    elif sponsor.active:
        status = "Está ativo e entra no rodízio" + ("" if sponsors.is_valid_on(sponsor, now_local().date())
                                                    else " quando chegar a data de validade")
    else:
        status = "Continua desativado: ative para entrar no rodízio"
    return f"'{art.name}' agora é o material de '{sponsor.name}' (tela cheia). {status}."


# ------------------------------------------------------------- links temporários
def base_url() -> str:
    return configured_public_url() or f"http://localhost:{get_settings().port}"


def create_upload_link(principal: Principal, label: str = "") -> str:
    """Endereço para enviar arquivos sem login, por tempo limitado, em nome de quem pediu."""
    raw = new_token(nbytes=24)
    with db_session() as session:
        session.execute(delete(UploadLink).where(UploadLink.expires_at < now_utc() - timedelta(days=1)))
        session.add(UploadLink(token_hash=sha256_hex(raw), user_id=principal.user_id, label=label.strip()[:200],
                               expires_at=now_utc() + timedelta(minutes=LINK_MINUTES)))
    return f"{base_url()}/enviar/{raw}"


def open_upload_link(raw: str, ip: str = "") -> tuple[UploadLink, Principal] | None:
    """O link e o usuário dono dele, se ainda valer e o usuário continuar com a permissão."""
    with db_session() as session:
        link = session.scalar(select(UploadLink).where(UploadLink.token_hash == sha256_hex(raw)))
        if link is None or link.expires_at <= now_utc() or link.file_count >= LINK_MAX_FILES:
            return None
        user = session.get(User, link.user_id)
        if user is None or not user.active:
            return None
        principal = principal_for_user(user, kind="link", credential_id=str(link.id), ip=ip)
    return (link, principal) if principal.has(PERMISSION) else None


def count_upload(link_id: int) -> bool:
    """Reserva uma vaga no link. False = o limite de arquivos acabou."""
    with db_session() as session:
        link = session.get(UploadLink, link_id)
        if link is None or link.file_count >= LINK_MAX_FILES:
            return False
        link.file_count += 1
        return True


def _view_signature(art_id: int, expires: int) -> str:
    key = get_settings().resolved_secret_key().encode("utf-8")
    return hmac.new(key, f"ver-arte:{art_id}:{expires}".encode(), hashlib.sha256).hexdigest()[:32]


def view_link(art_id: int) -> str:
    """Endereço para ver a arte sem login, por 24 horas."""
    expires = int(time.time()) + VIEW_HOURS * 3600
    return f"{base_url()}/ver-arte/{art_id}-{expires}-{_view_signature(art_id, expires)}"


def art_from_view_link(code: str) -> Art | None:
    match = re.fullmatch(r"([0-9]{1,12})-([0-9]{1,12})-([^-]+)", code)
    if match is None:
        return None
    art_id, expires = int(match[1]), int(match[2])
    if expires < time.time() or not safe_equals(match[3], _view_signature(art_id, expires)):
        return None
    try:
        return get_art(art_id)
    except ArtError:
        return None
