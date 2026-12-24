"""Desenho das artes: SVG escrito pelo agente -> PNG 1920x1080, e ajustes de imagem com Pillow."""

from __future__ import annotations

import base64
import io
import re
import subprocess
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageColor, ImageEnhance, ImageFilter, ImageOps

WIDTH, HEIGHT = 1920, 1080
MAX_SVG_CHARS = 200_000
MAX_ELEMENTS = 2000
MAX_IMAGES = 8
RENDER_TIMEOUT_S = 25

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
ET.register_namespace("", SVG_NS)
ET.register_namespace("xlink", XLINK_NS)

# Sem <use>/<symbol> (multiplicam elementos), <script>, <foreignObject> nem <style> (pode puxar arquivos).
ALLOWED_TAGS = frozenset(
    "svg g defs rect circle ellipse line polyline polygon path text tspan textPath linearGradient radialGradient "
    "stop clipPath mask pattern image marker title desc filter feBlend feColorMatrix feComponentTransfer feComposite "
    "feDropShadow feFlood feFuncA feFuncB feFuncG feFuncR feGaussianBlur feMerge feMergeNode feMorphology feOffset "
    "feTurbulence".split()
)
_ART_REF = re.compile(r"^arte:(\d{1,9})$", re.IGNORECASE)
_URL_FUNC = re.compile(r"url\(\s*['\"]?\s*([^)]*)\)", re.IGNORECASE)
_WORKER = Path(__file__).with_name("worker.py")
_one_at_a_time = threading.Lock()

ImageLoader = Callable[[int], tuple[bytes, str]]  # id da arte -> (bytes, mime)


class RenderError(ValueError):
    """Mensagem amigável (pt-BR), que o agente usa para corrigir o desenho."""


def _local(name: str) -> str:
    return name.rsplit("}", 1)[-1]


def prepare_svg(svg: str, load_image: ImageLoader) -> str:
    """Confere o SVG e devolve uma versão segura, com as artes da biblioteca embutidas.

    O desenhista abre arquivos do computador quando um href aponta para eles, então só passam referências
    internas (`#id`) e artes da biblioteca (`arte:ID`).
    """
    if len(svg) > MAX_SVG_CHARS:
        raise RenderError(f"SVG grande demais (máximo {MAX_SVG_CHARS} caracteres). Use href=\"arte:ID\" para imagens.")
    if re.search(r"<!\s*(DOCTYPE|ENTITY)", svg, re.IGNORECASE):
        raise RenderError("Tire o DOCTYPE/ENTITY do SVG.")
    try:
        root = ET.fromstring(svg.strip())
    except ET.ParseError as exc:
        raise RenderError(f"SVG inválido: {exc}") from exc
    if _local(root.tag) != "svg" or not root.tag.startswith("{" + SVG_NS + "}"):
        raise RenderError(f'O desenho precisa começar com <svg xmlns="{SVG_NS}" viewBox="0 0 {WIDTH} {HEIGHT}">.')

    images = 0
    cache: dict[int, str] = {}
    for count, element in enumerate(root.iter(), 1):
        if count > MAX_ELEMENTS:
            raise RenderError(f"Desenho com elementos demais (máximo {MAX_ELEMENTS}).")
        tag = _local(element.tag)
        if tag not in ALLOWED_TAGS or not element.tag.startswith("{" + SVG_NS + "}"):
            raise RenderError(f"Elemento <{tag}> não é aceito.")
        if tag == "svg" and element is not root:
            raise RenderError("Um <svg> dentro do outro não é aceito. Use <g>.")
        for name, value in list(element.attrib.items()):
            for target in _URL_FUNC.findall(value):
                if not target.strip().startswith("#"):
                    raise RenderError("url(...) só pode apontar para um id do próprio desenho, ex.: url(#degrade).")
            if not _local(name).lower().endswith("href"):
                continue
            value = value.strip()
            art = _ART_REF.match(value)
            if art and tag == "image":
                images += 1
                if images > MAX_IMAGES:
                    raise RenderError(f"Imagens demais no desenho (máximo {MAX_IMAGES}).")
                art_id = int(art.group(1))
                if art_id not in cache:
                    data, mime = load_image(art_id)
                    cache[art_id] = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
                element.set(name, cache[art_id])
            elif not value.startswith("#"):
                raise RenderError("Imagens só da biblioteca: use <image href=\"arte:ID\" .../> (veja listar_artes).")

    if not root.get("viewBox"):
        root.set("viewBox", f"0 0 {WIDTH} {HEIGHT}")
    root.set("width", str(WIDTH))
    root.set("height", str(HEIGHT))
    return ET.tostring(root, encoding="unicode")


def render_svg(safe_svg: str) -> bytes:
    """Desenha o SVG já conferido por `prepare_svg` num processo separado, de prioridade baixa."""
    flags = 0
    if sys.platform == "win32":
        # Prioridade baixa: o OBS roda no mesmo computador e tem preferência.
        flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
    with _one_at_a_time, tempfile.TemporaryDirectory(prefix="obs-arte-") as empty_dir:
        try:
            result = subprocess.run(  # noqa: S603 - executa só o worker deste projeto
                [sys.executable, "-I", str(_WORKER)], input=safe_svg.encode("utf-8"), capture_output=True,
                timeout=RENDER_TIMEOUT_S, cwd=empty_dir, creationflags=flags, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RenderError("O desenho demorou demais. Simplifique (menos filtros e elementos).") from exc
    if result.returncode != 0 or not result.stdout:
        detail = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RenderError("Não consegui desenhar o SVG" + (f": {detail[-1][:300]}" if detail else "."))
    return result.stdout


FRAMING = ("preencher", "fundo_desfocado", "fundo_cor")
FOCUS = {"centro": (0.5, 0.5), "topo": (0.5, 0.0), "base": (0.5, 1.0), "esquerda": (0.0, 0.5), "direita": (1.0, 0.5)}


def adjust_image(data: bytes, *, framing: str = "fundo_desfocado", focus: str = "centro", color: str = "#000000",
                 brightness: float = 1.0, contrast: float = 1.0, saturation: float = 1.0,
                 sharpness: float = 1.0) -> bytes:
    """Encaixa qualquer imagem na tela 1920x1080 e corrige luz e cor. Devolve PNG."""
    size = (WIDTH, HEIGHT)
    try:
        background_color = ImageColor.getrgb(color)[:3]
    except ValueError as exc:
        raise RenderError(f"Cor inválida: {color}. Use o formato #RRGGBB.") from exc
    with Image.open(io.BytesIO(data)) as source:
        img = source.convert("RGBA")
    rgb = img.convert("RGB")
    for enhancer, factor in ((ImageEnhance.Brightness, brightness), (ImageEnhance.Contrast, contrast),
                             (ImageEnhance.Color, saturation), (ImageEnhance.Sharpness, sharpness)):
        if factor != 1.0:
            rgb = enhancer(rgb).enhance(factor)
    rgb.putalpha(img.getchannel("A"))
    img = rgb

    if framing == "preencher":
        front = ImageOps.fit(img, size, Image.Resampling.LANCZOS, centering=FOCUS[focus])
        canvas = Image.new("RGB", size, background_color)
    else:
        front = ImageOps.contain(img, size, Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", size, background_color)
        if framing == "fundo_desfocado":
            # Desfoca pequeno e amplia: mesmo resultado visual, bem mais leve.
            small = (WIDTH // 8, HEIGHT // 8)
            blurred = ImageOps.fit(img, small, Image.Resampling.BILINEAR)
            base = Image.new("RGB", small, background_color)
            base.paste(blurred, mask=blurred.getchannel("A"))
            base = base.filter(ImageFilter.GaussianBlur(6)).resize(size, Image.Resampling.BICUBIC)
            canvas = ImageEnhance.Brightness(base).enhance(0.55)
    canvas.paste(front, ((WIDTH - front.width) // 2, (HEIGHT - front.height) // 2), mask=front.getchannel("A"))
    out = io.BytesIO()
    canvas.save(out, "PNG")
    return out.getvalue()


def preview_jpeg(source_file: Path | io.BytesIO, *, max_width: int = 1280, max_bytes: int = 90_000) -> bytes:
    """Versão leve para o agente ver (o Claude limita o tamanho da resposta das ferramentas)."""
    with Image.open(source_file) as source:
        img = ImageOps.exif_transpose(source)
        if img.mode in ("RGBA", "LA", "P"):
            rgba = img.convert("RGBA")
            # Transparência aparece sobre cinza, para dar para ver logo claro e logo escuro.
            flat = Image.new("RGB", rgba.size, (128, 128, 128))
            flat.paste(rgba, mask=rgba.getchannel("A"))
            img = flat
        else:
            img = img.convert("RGB")
    for width, quality in ((max_width, 80), (1024, 72), (800, 65), (640, 55), (480, 50)):
        version = img.copy()
        version.thumbnail((min(width, max_width), min(width, max_width)), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        version.save(out, "JPEG", quality=quality, optimize=True)
        if out.tell() <= max_bytes:
            break
    return out.getvalue()
