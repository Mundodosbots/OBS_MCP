"""Instalador: os scripts não têm erro de escrita, e as partes que mexem em arquivos fazem o que dizem, numa pasta
temporária. O que cria serviço e regra de firewall não roda aqui."""

from __future__ import annotations

import subprocess
from pathlib import Path
from xml.etree import ElementTree

import pytest

from app.config import REPO_DIR, Settings

SCRIPTS = REPO_DIR / "scripts"
PARSE = """
foreach ($file in Get-ChildItem '%s' -Filter *.ps1) {
  $errors = $null
  [Management.Automation.Language.Parser]::ParseFile($file.FullName, [ref]$null, [ref]$errors) | Out-Null
  $errors | ForEach-Object { "$($file.Name), linha $($_.Extent.StartLineNumber): $($_.Message)" }
}"""


def powershell(script: str) -> str:
    done = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
         f"[Console]::OutputEncoding = [Text.Encoding]::UTF8; . '{SCRIPTS / 'comum.ps1'}'; {script}"],
        capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0 and not done.stderr, done.stderr
    return done.stdout.strip()


def write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_scripts_sem_erro_de_escrita():
    files = list(SCRIPTS.glob("*.ps1"))
    assert len(files) == 5
    for file in files:  # sem o BOM, o PowerShell 5.1 lê os acentos errado
        assert file.read_bytes().startswith(b"\xef\xbb\xbf"), file.name
    assert powershell(PARSE % SCRIPTS) == ""


def test_env_da_primeira_instalacao(tmp_path):
    root, file = tmp_path / "OBS AGENTE", tmp_path / ".env"
    powershell(f"function Protect-Item {{}}; New-EnvFile '{REPO_DIR / '.env.example'}' '{file}' '{root}' 8771; "
               f"Set-EnvValue '{file}' 'NOVO' 'a=b'; if ((Get-EnvValue '{file}' 'NOVO') -ne 'a=b') {{ throw 'errado' }}")
    settings = Settings(_env_file=file)
    assert (settings.data_dir, settings.media_dir) == (root / "data", root / "media")
    assert (settings.host, settings.port, settings.timezone) == ("127.0.0.1", 8771, "America/Cuiaba")
    assert len(settings.secret_key) == 96
    text = file.read_text(encoding="utf-8")
    assert "Endereço público" in text and text.count("PORT=8771") == 1 and text.count("DATA_DIR=") == 1


def test_copia_do_programa(tmp_path):
    source, app = tmp_path / "OBS_MCP-main", tmp_path / "raiz" / "app"
    for name in ("app/main.py", "scripts/instalar.ps1", ".env.example", ".env", ".venv/novo.txt", ".git/config", "data/x.db"):
        write(source / name, "novo")
    for name in ("app/main.py", "app/que_nao_existe_mais.py", ".venv/python.exe"):
        write(app / name, "antigo")
    powershell(f"Copy-Program '{source}' '{app}'")
    files = {p.relative_to(app).as_posix(): p.read_text() for p in app.rglob("*") if p.is_file()}
    assert files == {"app/main.py": "novo", "scripts/instalar.ps1": "novo", ".env.example": "novo", ".venv/python.exe": "antigo"}
    write(app / ".git" / "config")
    assert "veio do git" in powershell(f"try {{ Copy-Program '{source}' '{app}' }} catch {{ $_.Exception.Message }}")


@pytest.mark.parametrize(("others", "expected"), [
    ([], "sim"), (["fotos/a.jpg"], "não"), (["fotos/a.jpg", ".env"], "sim")])  # com .env, já é uma instalação
def test_a_primeira_instalacao_so_numa_pasta_propria(tmp_path, others, expected):
    for name in ("app/pyproject.toml", *others):
        write(tmp_path / "raiz" / name)
    script = f"if (Test-OwnFolder '{tmp_path / 'raiz'}') {{ 'sim' }} else {{ 'não' }}; Get-DefaultRoot '{tmp_path / 'raiz' / 'app'}'"
    own, root = powershell(script).splitlines()
    assert own == expected and (root == str(tmp_path / "raiz")) == (expected == "sim")


def test_permissoes_das_pastas(tmp_path):
    """Só administradores mudam o que o serviço executa; os outros usuários só leem, e os dados nem isso."""
    write(tmp_path / "raiz" / "app" / "main.py")
    write(tmp_path / "raiz" / "data" / "obs_agente.db")
    show = "(Get-Acl $_).Access | ForEach-Object { \"$($_.IdentityReference.Translate([Security.Principal.SecurityIdentifier])) $($_.FileSystemRights)\" }"
    output = powershell(f"""
        $root = '{tmp_path / "raiz"}'
        Protect-Item $root; Protect-Item "$root\\data" -OnlyAdmins
        "$root\\app\\main.py", "$root\\data" | ForEach-Object {{ '-'; {show} }}
        icacls $root /reset /T /Q | Out-Null""")
    _, program, data = [set(part.split("\n")) - {""} for part in f"\n{output}\n".split("-\n")]
    full = {"S-1-5-18 FullControl", "S-1-5-32-544 FullControl"}
    assert program == full | {"S-1-5-32-545 ReadAndExecute, Synchronize"}
    assert data == full


def test_servico(tmp_path):
    root = "D:\\Rádio & Cia"
    powershell(f"Write-ServiceXml '{SCRIPTS / 'winsw.xml'}' '{tmp_path / 'servico.xml'}' '{root}'")
    service = ElementTree.parse(tmp_path / "servico.xml").getroot()
    values = {child.tag: child.text for child in service if child.text}
    assert values["id"] == powershell("$ServiceId") == "obs-agente"
    assert values["executable"] == root + "\\app\\.venv\\Scripts\\python.exe" and values["workingdirectory"] == root + "\\app"
    assert {e.get("name"): e.get("value") for e in service.iter("env")}["OBS_AGENTE_ENV_FILE"] == root + "\\.env"
    assert int(powershell("$DefaultPort")) == Settings.model_fields["port"].default


def test_acha_o_uv_instalado_na_conta_de_outro_usuario(tmp_path):
    uv = write(tmp_path / "Users" / "joana" / "AppData" / "Local" / "Microsoft" / "WinGet" / "Links" / "uv.exe")
    assert powershell(f"$env:Path = ''; $env:SystemDrive = '{tmp_path}'; Find-Uv") == str(uv)
    missing = powershell(f"$env:Path = ''; $env:SystemDrive = '{tmp_path / 'vazio'}'; try {{ Find-Uv }} catch {{ $_.Exception.Message }}")
    assert "winget install" in missing
