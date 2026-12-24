"""Gera extensao/dist/obs-controller.mcpb, o arquivo que instala a extensão no Claude com dois cliques.

    cd extensao
    uv run python scripts/empacotar.py
"""

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAYOUTS = ROOT.parent / "layouts"
FILES = ["manifest.json", "pyproject.toml", "uv.lock", ".python-version", "obs_controller/*.py"]
ARTS = ["arte.js", "noticia.html", "patrocinio_card.html"]


def build(target: Path = ROOT / "dist" / "obs-controller.mcpb") -> Path:
    target.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as bundle:
        for pattern in FILES:
            for path in sorted(ROOT.glob(pattern)):
                bundle.write(path, path.relative_to(ROOT).as_posix())
        for name in ARTS:
            bundle.write(LAYOUTS / name, f"layouts/{name}")
    return target


if __name__ == "__main__":
    print(build())
