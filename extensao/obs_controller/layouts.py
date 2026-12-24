"""Artes animadas em HTML, mostradas no OBS por uma fonte "Navegador".

Cada layout diz o que aceita nas próprias <meta>: `campos` (vão pela URL), `janela` (x,y,largura,altura da câmera).
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlencode

import httpx

_HERE = Path(__file__).resolve().parent.parent
# No pacote .mcpb os layouts vêm ao lado do código; no repositório a fonte única é a pasta layouts/ da raiz.
PACKAGED = next(folder for folder in (_HERE / "layouts", _HERE.parent / "layouts") if folder.is_dir())
# O OBS precisa enxergar os arquivos mesmo com o Claude fechado, então eles moram na pasta do usuário.
FOLDER = Path(os.environ.get("OBS_LAYOUTS_DIR") or Path.home() / "OBS controller" / "layouts")
IMAGE_FIELDS = {"imagem", "logo"}
_META = re.compile(r'<meta name="(campos|janela)" content="([^"]*)"')


@dataclass(frozen=True)
class Layout:
    path: Path
    fields: list[str]
    window: tuple[int, int, int, int] | None


def install() -> None:
    """Põe em FOLDER os layouts que vêm no pacote. Layouts com outros nomes ficam como estão."""
    FOLDER.mkdir(parents=True, exist_ok=True)
    for source in PACKAGED.iterdir():
        target, content = FOLDER / source.name, source.read_bytes()
        if not target.exists() or target.read_bytes() != content:
            target.write_bytes(content)


def available() -> dict[str, Layout]:
    found = {}
    for path in sorted(FOLDER.glob("*.html")):
        meta = dict(_META.findall(path.read_text(encoding="utf-8")))
        if not meta.get("campos"):  # o gc.html é do sistema completo e não se preenche por aqui
            continue
        window = tuple(int(n) for n in meta["janela"].split(",")) if meta.get("janela") else None
        found[path.stem] = Layout(path, meta["campos"].split(","), window)
    return found


async def _image_file(value: str) -> Path:
    """Arquivo da imagem neste PC. Se for um endereço, baixa antes: na hora de ir ao ar a internet pode falhar."""
    if not value.startswith(("http://", "https://")):
        path = Path(value)
        if not path.is_file():
            raise ValueError(f"Não achei a imagem {value} neste PC. Use o caminho completo do arquivo ou um endereço https.")
        return path
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15) as http:
            reply = (await http.get(value)).raise_for_status()
    except httpx.HTTPError as error:
        raise ValueError(f"Não consegui baixar a imagem {value}: {error}") from error
    kind = reply.headers.get("content-type", "").split(";")[0]
    if not kind.startswith("image/"):
        raise ValueError(f"O endereço {value} não é de uma imagem ({kind or 'tipo desconhecido'}).")
    name = hashlib.sha256(value.encode()).hexdigest()[:16] + (mimetypes.guess_extension(kind, strict=False) or ".jpg")
    path = FOLDER.parent / "imagens" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(reply.content)
    return path


async def url_for(layout: Layout, values: dict[str, str]) -> str:
    """Endereço do layout com os campos preenchidos."""
    unknown = sorted(set(values) - set(layout.fields))
    if unknown:
        raise ValueError(f"O layout {layout.path.stem} não tem o campo {', '.join(unknown)}. Campos: {', '.join(layout.fields)}.")
    query = {
        name: (await _image_file(value)).resolve().as_uri() if name in IMAGE_FIELDS and value else value
        for name, value in values.items()
    }
    return f"{layout.path.resolve().as_uri()}?{urlencode(query, quote_via=quote)}"
