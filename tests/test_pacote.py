"""O instalador .mcpb: completo, sem sobras e com as versões batendo."""

import json
import tomllib
import zipfile

from scripts.empacotar import ROOT, build


def test_pacote_tem_tudo_e_nada_alem(tmp_path):
    names = set(zipfile.ZipFile(build(tmp_path / "x.mcpb")).namelist())
    code = {p.relative_to(ROOT).as_posix() for p in ROOT.glob("obs_controller/*.py")}
    arts = {p.relative_to(ROOT).as_posix() for p in ROOT.glob("layouts/*")}
    assert names == {"manifest.json", "pyproject.toml", "uv.lock", ".python-version"} | code | arts
    assert "layouts/arte.js" in names and "obs_controller/server.py" in names


def test_manifesto():
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert manifest["version"] == project["version"]
    assert manifest["user_config"]["password"]["sensitive"] is True
    env = manifest["server"]["mcp_config"]["env"]
    assert env["OBS_HOST"] == "127.0.0.1"  # o OBS é o deste PC; a porta nunca fica exposta por nós
    assert {v for v in env.values() if v.startswith("$")} == {f"${{user_config.{k}}}" for k in manifest["user_config"]}
