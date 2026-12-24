"""Download e conversão de imagens (Pillow) para arquivos locais que o OBS consegue ler."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

from PIL import Image, ImageOps

from app.backup import reason
from app.net import fetch_public

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
TARGET_SIZE = (1920, 1080)


class ImageError(Exception):
    """Imagem recusada, com o motivo em português."""


def convert(data: bytes, dest: Path, fmt: str, max_size: tuple[int, int] = TARGET_SIZE) -> Path:
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = ImageOps.exif_transpose(img)
            if fmt == "JPEG":
                if img.mode in ("RGBA", "LA", "P"):
                    img = img.convert("RGBA")
                    background = Image.new("RGB", img.size, (0, 0, 0))
                    background.paste(img, mask=img.split()[-1])
                    img = background
                else:
                    img = img.convert("RGB")
            elif img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA")
            img.thumbnail(max_size, Image.Resampling.LANCZOS)
    except Exception as exc:  # noqa: BLE001 - o Pillow levanta erros variados com arquivo corrompido
        raise ImageError("Não reconheci a imagem (arquivo estragado ou formato não aceito).") from exc
    partial = dest.with_name(dest.name + ".parcial")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        img.save(partial, fmt, optimize=True, **({"quality": 88} if fmt == "JPEG" else {}))
        return partial.replace(dest)
    except OSError as exc:
        raise ImageError(f"Não consegui guardar a imagem: {reason(exc)}.") from exc
    finally:
        partial.unlink(missing_ok=True)


async def download(url: str, dest: Path, fmt: str = "JPEG") -> Path:
    return await asyncio.to_thread(convert, await fetch_public(url, max_bytes=MAX_DOWNLOAD_BYTES), dest, fmt)
