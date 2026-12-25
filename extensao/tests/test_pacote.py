"""O instalador .mcpb: completo, sem sobras e com as versões batendo."""

import json
import os
import subprocess
import sys
import tomllib
import zipfile

from scripts.empacotar import ARTS, READY, ROOT, build


def contents(path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as bundle:
        return {name: bundle.read(name) for name in bundle.namelist()}


def test_pacote_tem_tudo_e_nada_alem(tmp_path):
    names = set(contents(build(tmp_path / "x.mcpb")))
    code = {p.relative_to(ROOT).as_posix() for p in ROOT.glob("obs_controller/*.py")}
    assert names == {"manifest.json", "pyproject.toml", "uv.lock", ".python-version"} | code | {f"layouts/{n}" for n in ARTS}
    assert "obs_controller/server.py" in names


def test_pacote_pronto_esta_em_dia(tmp_path):
    """É o arquivo que a pessoa baixa do repositório. Se falhar, rode: uv run python scripts/empacotar.py"""
    ready, now = contents(READY), contents(build(tmp_path / "x.mcpb"))
    assert sorted(ready) == sorted(now)
    assert [name for name in now if ready[name] != now[name]] == []


def test_extensao_instalada_usa_os_layouts_do_pacote(tmp_path):
    """Fora do repositório não existe a pasta layouts/ da raiz: a extensão tem de achar a que veio no pacote."""
    zipfile.ZipFile(build(tmp_path / "x.mcpb")).extractall(tmp_path / "instalada")
    env = os.environ | {"OBS_LAYOUTS_DIR": str(tmp_path / "usuario")}
    code = "from obs_controller import layouts; layouts.install(); print(layouts.PACKAGED); print(sorted(layouts.available()))"
    out = subprocess.run([sys.executable, "-c", code], cwd=tmp_path / "instalada", env=env, capture_output=True,
                         text=True, check=True).stdout.splitlines()
    assert out == [str((tmp_path / "instalada" / "layouts").resolve()), "['noticia', 'patrocinio_card']"]


def test_manifesto():
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert manifest["version"] == project["version"]
    assert manifest["user_config"]["password"]["sensitive"] is True
    env = manifest["server"]["mcp_config"]["env"]
    assert env["OBS_HOST"] == "127.0.0.1"  # o OBS é o deste PC; a porta nunca fica exposta por nós
    assert {v for v in env.values() if v.startswith("$")} == {f"${{user_config.{k}}}" for k in manifest["user_config"]}
