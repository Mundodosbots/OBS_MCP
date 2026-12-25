"""Gera extensao/obs-controller.mcpb, o arquivo que instala a extensão no Claude.

    cd extensao
    uv run python scripts/empacotar.py

Ele vai pronto no repositório: gere de novo a cada mudança na extensão ou nas artes (um teste avisa se ficar para trás).
"""

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
READY = ROOT / "obs-controller.mcpb"
LAYOUTS = ROOT.parent / "layouts"
FILES = ["manifest.json", "pyproject.toml", "uv.lock", ".python-version", "obs_controller/*.py"]
ARTS = ["arte.js", "noticia.html", "patrocinio_card.html"]


def build(target: Path = READY) -> Path:
    files = {path.relative_to(ROOT).as_posix(): path for pattern in FILES for path in sorted(ROOT.glob(pattern))}
    files |= {f"layouts/{name}": LAYOUTS / name for name in ARTS}
    with zipfile.ZipFile(target, "w") as bundle:
        for name, path in files.items():
            info = zipfile.ZipInfo(name)  # sem a data do arquivo: o mesmo conteúdo gera sempre o mesmo pacote
            info.compress_type, info.external_attr = zipfile.ZIP_DEFLATED, 0o100644 << 16
            bundle.writestr(info, path.read_bytes().replace(b"\r\n", b"\n"))  # o git do Windows muda o fim das linhas
    return target


if __name__ == "__main__":
    print(build())
