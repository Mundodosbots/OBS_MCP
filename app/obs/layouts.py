"""Artes animadas em HTML da pasta `layouts/`, mostradas no OBS por uma fonte "Navegador".

Cada arte diz o que aceita nas próprias <meta>: `campos` (vão pelo endereço) e `janela` (x,y,largura,altura da câmera).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlencode

from app.obs.client import ObsError

FOLDER = Path(__file__).resolve().parents[2] / "layouts"
IMAGE_FIELDS = {"imagem", "logo"}  # valem o caminho de um arquivo deste PC
SIZE = (1920, 1080)
_META = re.compile(r'<meta name="(campos|janela)" content="([^"]*)"')


@dataclass(frozen=True)
class Layout:
    name: str
    path: Path
    fields: tuple[str, ...]
    window: tuple[int, int, int, int] | None

    def url(self, values: dict[str, str]) -> str:
        """Endereço da arte com os campos preenchidos."""
        unknown = sorted(set(values) - set(self.fields))
        if unknown:
            raise ObsError(f"O layout {self.name} não tem o campo {', '.join(unknown)}. Campos: {', '.join(self.fields)}.")
        query = {k: Path(v).resolve().as_uri() if k in IMAGE_FIELDS and v else v for k, v in values.items()}
        return f"{self.path.as_uri()}?{urlencode(query, quote_via=quote)}"

    def window_box(self, canvas: tuple[int, int]) -> tuple[float, float, float, float] | None:
        """Lugar da janelinha da câmera na tela do OBS, que pode não ser 1920x1080."""
        if self.window is None:
            return None
        x, y, width, height = self.window
        scale_x, scale_y = canvas[0] / SIZE[0], canvas[1] / SIZE[1]
        return x * scale_x, y * scale_y, width * scale_x, height * scale_y


def available() -> dict[str, Layout]:
    found = {}
    for path in sorted(FOLDER.glob("*.html")):
        meta = dict(_META.findall(path.read_text(encoding="utf-8")))
        if meta.get("campos"):  # o gc.html não tem: quem preenche é o próprio sistema
            window = tuple(int(n) for n in meta["janela"].split(",")) if meta.get("janela") else None
            found[path.stem] = Layout(path.stem, path, tuple(meta["campos"].split(",")), window)
    return found


def get(name: str) -> Layout:
    options = available()
    if name not in options:
        raise ObsError(f"Não existe o layout '{name}'. Layouts: {', '.join(options)}.")
    return options[name]


def gc_url() -> str:
    """Endereço da página do GC. Leva a versão do arquivo: quando ele muda, o OBS recarrega a página."""
    path = FOLDER / "gc.html"
    return f"{path.as_uri()}?v={hashlib.sha256(path.read_bytes()).hexdigest()[:8]}"
