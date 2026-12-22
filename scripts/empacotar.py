"""Gera dist/obs-controller.mcpb, o arquivo que instala tudo no Claude com dois cliques.

    uv run python scripts/empacotar.py
"""

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES = ["manifest.json", "pyproject.toml", "uv.lock", ".python-version", "obs_controller/*.py", "layouts/*"]


def build(target: Path = ROOT / "dist" / "obs-controller.mcpb") -> Path:
    target.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as bundle:
        for pattern in FILES:
            for path in sorted(ROOT.glob(pattern)):
                bundle.write(path, path.relative_to(ROOT).as_posix())
    return target


if __name__ == "__main__":
    print(build())
