"""Instalador: os scripts não têm erro de escrita, e as partes que mexem em arquivos fazem o que dizem, numa pasta
temporária. O que cria serviço e regra de firewall não roda aqui."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import venv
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


def mark(path: Path) -> Path:
    """Onde o Windows anota de onde veio o arquivo."""
    return Path(f"{path}:Zone.Identifier")


def from_internet(path: Path) -> Path:
    mark(path).write_text("[ZoneTransfer]\nZoneId=3\n")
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
    for name in ("app/main.py", "scripts/instalar.ps1", "INSTALAR.bat", ".env.example", ".env", ".venv/novo.txt", ".git/config",
                 "data/x.db"):
        from_internet(write(source / name, "novo"))
    for name in ("app/main.py", "app/que_nao_existe_mais.py", ".venv/python.exe"):
        write(app / name, "antigo")
    powershell(f"Copy-Program '{source}' '{app}'")
    files = {p.relative_to(app).as_posix(): p.read_text() for p in app.rglob("*") if p.is_file()}
    assert files == {"app/main.py": "novo", "scripts/instalar.ps1": "novo", "INSTALAR.bat": "novo", ".env.example": "novo",
                     ".venv/python.exe": "antigo"}
    for name in ("scripts/instalar.ps1", "INSTALAR.bat"):  # com a marca, o Windows avisaria a cada vez
        assert not mark(app / name).exists()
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


WINGET = "Users/joana/AppData/Local/Microsoft/WinGet"


@pytest.mark.parametrize("folder", [f"{WINGET}/Links", "Program Files/WinGet/Links",
                                    f"{WINGET}/Packages/astral-sh.uv_Microsoft.Winget.Source_8wekyb3d8bbwe"])
def test_acha_o_uv_instalado_em_outra_conta_ou_para_todos(tmp_path, folder):
    find = "$env:Path = ''; $env:SystemDrive = '%s'; Find-Uv"
    assert powershell(find % tmp_path) == ""
    uv = write(tmp_path / folder / "uv.exe")
    assert Path(powershell(find % tmp_path)) == uv


# ------------------------------------------------------------------ atualização que falha
# O instalar.ps1 e o atualizar.ps1 inteiros, com um Windows de mentira: serviço, permissões e resposta do sistema.
WINDOWS = """
$Here = '{here}'
$Shortcut = "$Here\\atalho.url"
function Test-Admin {{ $true }}
function Protect-Item {{}}
function Assert-PortFree {{}}
function Install-WinSW {{}}
function Find-Uv {{ "$Here\\uv.cmd" }}
function Get-InstalledRoot {{ "$Here\\raiz" }}
function Get-Service {{ [CmdletBinding()] param($Name)
    New-Object PSObject -Property @{{ Status = (Get-Content "$Here\\servico.txt") }} | Add-Member ScriptMethod WaitForStatus {{}} -PassThru }}
function Start-Service {{ [CmdletBinding()] param($Name) Set-Content "$Here\\servico.txt" "Running" }}
function Stop-Service {{ [CmdletBinding()] param($Name, [switch]$Force) Set-Content "$Here\\servico.txt" "Stopped" }}
function Get-Health {{
    $version = Get-Content "$Here\\raiz\\app\\versao.txt"
    if ((Get-Content "$Here\\servico.txt") -eq "Running" -and "$version $env:FALHA" -ne "2 sem resposta") {{
        New-Object PSObject -Property @{{ versao = $version; automacao = "DESLIGADO"; obs = @{{ conectado = $true }} }} }} }}
"""
UV = """@echo off
del .venv\\antiga.txt
echo nova> .venv\\nova.txt
if "%FALHA%"=="dependencias" exit /b 1
exit /b 0
"""
MIGRATE = """import os, pathlib, sys
data = pathlib.Path("../data")
(data / "obs_agente.db").write_text("banco novo, pela metade")
(data / "obs_agente.db-wal").write_text("resto")
sys.exit(os.environ["FALHA"] == "banco")
"""


def program(folder: Path, here: Path, version: str) -> None:
    shutil.copytree(SCRIPTS, folder / "scripts", dirs_exist_ok=True)
    with (folder / "scripts" / "comum.ps1").open("a", encoding="utf-8") as shared:
        shared.write(WINDOWS.format(here=here))
    write(folder / "app" / "__main__.py", MIGRATE)
    write(folder / "versao.txt", version)
    write(folder / f"so-na-{version}.txt")
    write(folder / ".gitignore", ".venv\n__pycache__\n")


@pytest.fixture
def installed(tmp_path) -> Path:
    """Versão 1 instalada e no ar."""
    root = tmp_path / "raiz"
    program(root / "app", tmp_path, "1")
    venv.create(root / "app" / ".venv")
    for name in ("app/.venv/antiga.txt", "media/video.mp4", "data/secret_key", "data/copias/banco/uma.db"):
        write(root / name)
    write(root / "data" / "obs_agente.db", "banco com os dados")
    write(root / ".env", f"PORT=8770\nHOST=127.0.0.1\nDATA_DIR={root / 'data'}\n")
    write(tmp_path / "uv.cmd", UV)
    write(tmp_path / "servico.txt", "Running")
    (root / "servico").mkdir()
    powershell(f"Write-ServiceXml '{SCRIPTS / 'winsw.xml'}' '{root / 'servico' / 'obs-agente.xml'}' '{root}'")
    return root


def contents(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*")
            if path.is_file() and "__pycache__" not in path.parts}


def run_script(script: Path, args: str = "", *, failing: str) -> str:
    command = f"[Console]::OutputEncoding = [Text.Encoding]::UTF8; & '{script}' {args}; exit $LASTEXITCODE"
    done = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                          capture_output=True, encoding="utf-8", timeout=60, env={**os.environ, "FALHA": failing})
    assert (done.returncode != 0) == bool(failing) and not done.stderr, done.stdout + done.stderr
    return done.stdout


@pytest.mark.parametrize("failing", ["dependencias", "banco", "sem resposta"])
def test_atualizacao_que_falha_devolve_a_versao_de_antes(installed, tmp_path, failing):
    before = contents(installed)
    program(tmp_path / "OBS_MCP-main", tmp_path, "2")
    out = run_script(tmp_path / "OBS_MCP-main" / "scripts" / "instalar.ps1", f"-Raiz '{installed}' -SemPerguntas", failing=failing)
    assert "Não deu certo" in out and "voltaram" in out and "no ar de novo: versão 1" in out
    assert contents(installed) == before  # programa, dependências, .env e banco


def test_atualizacao_que_da_certo_nao_deixa_sobra(installed, tmp_path):
    program(tmp_path / "OBS_MCP-main", tmp_path, "2")
    out = run_script(tmp_path / "OBS_MCP-main" / "scripts" / "instalar.ps1", f"-Raiz '{installed}' -SemPerguntas", failing="")
    assert "No ar: versão 2" in out and "Não deu certo" not in out
    assert {path.name for path in installed.iterdir()} == {"app", "data", "media", "python", "servico", ".env"}
    assert (installed / "app" / "so-na-2.txt").is_file() and not (installed / "app" / "so-na-1.txt").exists()


@pytest.mark.skipif(shutil.which("git") is None, reason="precisa do git")
@pytest.mark.parametrize("failing", ["banco", ""])
def test_atualizacao_de_uma_instalacao_feita_com_o_git(installed, tmp_path, failing):
    def git(folder: Path, *args: str) -> str:
        return subprocess.run(["git", "-C", str(folder), "-c", "user.name=Teste", "-c", "user.email=teste@exemplo.test", *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    app, online = installed / "app", tmp_path / "github"
    git(app, "init", "-q", "-b", "main")
    git(app, "add", "-A")
    git(app, "commit", "-q", "-m", "versão 1")
    git(tmp_path, "clone", "-q", str(app), str(online))
    git(app, "remote", "add", "origin", str(online))
    git(app, "fetch", "-q")
    git(app, "branch", "-q", "--set-upstream-to=origin/main")
    (online / "so-na-1.txt").unlink()
    write(online / "versao.txt", "2")
    git(online, "commit", "-q", "-a", "-m", "versão 2")
    before = contents(app / "app") | {"commit": git(app, "rev-parse", "HEAD")}

    out = run_script(app / "scripts" / "atualizar.ps1", failing=failing)
    assert f"no ar{' de novo' if failing else ''}: versão {'1' if failing else '2'}".lower() in out.lower()
    assert git(app, "status", "--porcelain") == ""
    if failing:
        assert contents(app / "app") | {"commit": git(app, "rev-parse", "HEAD")} == before
        assert (installed / "data" / "obs_agente.db").read_text() == "banco com os dados"
    assert not list(installed.glob("anterior*")) and not list(installed.glob("atualizacao*"))


def test_sem_espaco_para_guardar_nada_muda(installed, tmp_path):
    before = contents(installed)
    program(tmp_path / "OBS_MCP-main", tmp_path, "2")
    with (tmp_path / "OBS_MCP-main" / "scripts" / "comum.ps1").open("a", encoding="utf-8") as shared:
        shared.write('function Copy-Folder { throw "disco cheio" }')
    out = run_script(tmp_path / "OBS_MCP-main" / "scripts" / "instalar.ps1", f"-Raiz '{installed}' -SemPerguntas", failing="disco")
    assert "Não deu certo: disco cheio" in out and "no ar de novo: versão 1" in out
    assert contents(installed) == before


def test_se_nem_a_volta_da_certo_diz_onde_esta_guardado(installed, tmp_path):
    """Sem disco para devolver tudo: o que funcionava não pode ser apagado, nem pela próxima tentativa."""
    out = powershell(WINDOWS.format(here=tmp_path) + f"""
        $saved = Save-Previous '{installed}'
        function Copy-Folder {{ throw "disco cheio" }}
        Undo-Update '{installed}' $saved $true
        $saved""")
    saved = Path(out.splitlines()[-1])
    assert "disco cheio" in out and f"em {saved}. Não apague" in out and "no ar" not in out.partition("disco cheio")[2]
    assert (saved / "data" / "obs_agente.db").read_text() == "banco com os dados" and (saved / "app" / "versao.txt").is_file()
    assert re.fullmatch(r"anterior-\d{8}_\d{6}", saved.name)


@pytest.mark.parametrize("answer", ["$true", "$false"])
def test_sem_o_uv_oferece_instalar(tmp_path, answer):
    """Só com o sim da pessoa. Sem ele, diz o comando e não muda nada no PC."""
    program(tmp_path / "OBS_MCP-main", tmp_path, "2")
    with (tmp_path / "OBS_MCP-main" / "scripts" / "comum.ps1").open("a", encoding="utf-8") as shared:
        shared.write(f"""
            function Find-Uv {{ if (Test-Path "$Here\\uv.cmd") {{ "$Here\\uv.cmd" }} }}
            function winget.exe {{ Write-Host "winget $args"; Set-Content "$Here\\uv.cmd" "@exit /b 1" }}
            function Confirm-Yes([string]$Question, [bool]$Default) {{ Write-Host $Question; {answer} }}""")
    write(tmp_path / "servico.txt", "Stopped")
    shutil.copy(REPO_DIR / ".env.example", tmp_path / "OBS_MCP-main")
    out = run_script(tmp_path / "OBS_MCP-main" / "scripts" / "instalar.ps1", f"-Raiz '{tmp_path / 'raiz'}'", failing="dependencias")
    assert "Instalar o uv agora" in out
    if answer == "$true":
        assert "winget install --id=astral-sh.uv -e --source winget" in out and "Não consegui instalar as dependências" in out
    else:
        assert "Falta o programa 'uv'" in out and out.count("winget install") == 1 and not (tmp_path / "raiz").exists()


def test_primeira_instalacao_que_falha_nao_promete_volta(tmp_path):
    program(tmp_path / "OBS_MCP-main", tmp_path, "2")
    write(tmp_path / "uv.cmd", "@exit /b 1")
    write(tmp_path / "servico.txt", "Stopped")
    shutil.copy(REPO_DIR / ".env.example", tmp_path / "OBS_MCP-main")
    out = run_script(tmp_path / "OBS_MCP-main" / "scripts" / "instalar.ps1", f"-Raiz '{tmp_path / 'raiz'}' -SemPerguntas",
                     failing="dependencias")
    assert "Não deu certo" in out and "volt" not in out.partition("Não deu certo")[2]


# ------------------------------------------------------------------ dois cliques
# De fábrica, o Windows não roda scripts. No 11 mais novo, nem pelo "Executar com o PowerShell" do botão direito.
BLOCKED = {**os.environ, "PSExecutionPolicyPreference": "Restricted", "FALHA": "nenhuma"}
SHOW = 'param([int]$Porta, [switch]$Janela)\n"$(Get-ExecutionPolicy) $Porta $Janela"\n'


def double_click(file: Path, args: str = "", encoding: str = "oem") -> subprocess.CompletedProcess[str]:
    return subprocess.run(f'cmd.exe /d /c ""{file}" {args}"', capture_output=True, encoding=encoding, timeout=60,
                          stdin=subprocess.DEVNULL, env=BLOCKED, creationflags=subprocess.CREATE_NO_WINDOW)


@pytest.fixture
def extracted(tmp_path) -> Path:
    """O ZIP do GitHub extraído, com um instalar.ps1 que só mostra como foi chamado."""
    folder = tmp_path / "Rádio & cia (1)" / "OBS_MCP-main"
    from_internet(write(folder / "scripts" / "instalar.ps1", SHOW))
    from_internet(Path(shutil.copy(REPO_DIR / "INSTALAR.bat", folder)))
    return folder


def test_um_arquivo_de_dois_cliques_para_cada_script():
    files = {path.stem: path.read_bytes() for path in REPO_DIR.glob("*.bat")}
    assert {name.lower() for name in files} == {path.stem for path in SCRIPTS.glob("*.ps1")} - {"comum"}
    assert len(set(files.values())) == 1  # cada um abre o script que tem o nome dele
    assert files["INSTALAR"].count(b"\n") == files["INSTALAR"].count(b"\r\n")  # sem isso, o Windows se perde nos desvios
    assert "*.bat -text" in (REPO_DIR / ".gitattributes").read_text().splitlines()  # e o ZIP do GitHub também vai assim


def test_dois_cliques_funcionam_onde_o_windows_bloqueia_scripts(extracted):
    direct = subprocess.run(["powershell.exe", "-File", extracted / "scripts" / "instalar.ps1"], capture_output=True, timeout=60,
                            env=BLOCKED)
    assert direct.returncode != 0 and not direct.stdout  # o PC do teste bloqueia mesmo
    done = double_click(extracted / "INSTALAR.bat", "-Porta 8771")
    assert (done.returncode, done.stdout.split()) == (0, ["Bypass", "8771", "True"]), done.stdout + done.stderr


def test_aberto_de_dentro_do_zip_diz_para_extrair(tmp_path):
    shutil.copy(REPO_DIR / "INSTALAR.bat", tmp_path)  # o Windows tira do ZIP só o arquivo clicado
    done = double_click(tmp_path / "INSTALAR.bat", encoding="utf-8")
    assert done.returncode == 1 and "botão direito" in done.stdout and "Extrair Tudo" in done.stdout and not done.stderr


def test_a_atualizacao_troca_o_arquivo_que_esta_rodando(extracted):
    """O Windows lê o .bat do disco enquanto ele roda: a versão nova não pode entrar no meio da antiga."""
    file = extracted / "INSTALAR.bat"
    write(extracted / "scripts" / "instalar.ps1",
          "param([switch]$Janela)\nSet-Content \"$PSScriptRoot\\..\\INSTALAR.bat\" (('echo SOBRA' + [char]10) * 400)\n")
    done = double_click(file)
    assert file.read_bytes().startswith(b"echo SOBRA") and done.returncode == 0 and not done.stdout.strip(), done.stdout


@pytest.mark.parametrize("answer", ["sim", "não"])
def test_pede_a_permissao_de_administrador(extracted, tmp_path, answer):
    program(extracted, tmp_path, "2")
    with (extracted / "scripts" / "comum.ps1").open("a", encoding="utf-8") as shared:
        shared.write(f"""
            function Test-Admin {{ $false }}
            function Start-Process {{ param($File, $Verb, $ArgumentList)
                if ("{answer}" -eq "não") {{ throw "cancelado" }}
                Set-Content "$Here\\pedido.txt" (@($File, $Verb) + $ArgumentList) }}""")
    done = double_click(extracted / "INSTALAR.bat", "-Porta 8771")
    if answer == "sim":
        file, verb, *args = (tmp_path / "pedido.txt").read_text().splitlines()
        assert (done.returncode, file, verb, args.count("-Janela")) == (0, "powershell.exe", "RunAs", 1)
        assert args[args.index("-Porta") + 1] == '"8771"'
    else:  # a janela não some antes de a pessoa ler o motivo
        assert done.returncode == 1 and "Sem a permissão de administrador" in done.stdout


def test_a_instalacao_inteira_com_dois_cliques(installed, extracted, tmp_path):
    program(extracted, tmp_path, "2")
    done = double_click(extracted / "INSTALAR.bat", f'-Raiz "{installed}" -SemPerguntas')
    assert done.returncode == 0 and "No ar: versão 2" in done.stdout and not done.stderr, done.stdout + done.stderr
    assert (installed / "app" / "INSTALAR.bat").is_file()
