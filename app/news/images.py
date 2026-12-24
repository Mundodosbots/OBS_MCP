"""Download e conversão de imagens (Pillow) para arquivos locais que o OBS consegue ler."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import httpx
from PIL import Image, ImageOps

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
TARGET_SIZE = (1920, 1080)


class ImageError(Exception):
    pass


async def download_bytes(url: str, *, timeout_s: float = 15.0) -> bytes:
    if not url.lower().startswith(("http://", "https://")):
        raise ImageError("URL de imagem inválida")
    try:
        async with httpx.AsyncClient(timeout=timeout_s, follow_redirects=True,
                                     headers={"User-Agent": "obs-agente/1.0"}) as client:
            async with client.stream("GET", url) as response:
                if response.status_code != 200:
                    raise ImageError(f"HTTP {response.status_code} ao baixar a imagem")
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise ImageError("imagem grande demais")
                    chunks.append(chunk)
                return b"".join(chunks)
    except httpx.HTTPError as exc:
        raise ImageError(f"falha ao baixar a imagem: {exc}") from exc


def _convert(data: bytes, dest: Path, fmt: str, max_size: tuple[int, int]) -> Path:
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
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + ".tmp")
            if fmt == "JPEG":
                img.save(tmp, "JPEG", quality=88, optimize=True)
            else:
                img.save(tmp, "PNG", optimize=True)
            tmp.replace(dest)
            return dest
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ImageError(f"arquivo de imagem inválido: {exc}") from exc


async def save_as_jpeg(data: bytes, dest: Path, max_size: tuple[int, int] = TARGET_SIZE) -> Path:
    return await asyncio.to_thread(_convert, data, dest, "JPEG", max_size)


async def save_as_png(data: bytes, dest: Path, max_size: tuple[int, int] = TARGET_SIZE) -> Path:
    return await asyncio.to_thread(_convert, data, dest, "PNG", max_size)


async def download_to_jpeg(url: str, dest: Path) -> Path:
    data = await download_bytes(url)
    return await save_as_jpeg(data, dest)
