# O que os scripts desta pasta dividem. Feito para o PowerShell 5.1, que já vem no Windows.
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"  # a barra de progresso deixa os downloads muito lentos
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$ServiceId = "obs-agente"
$FirewallRule = "OBS Agente (painel)"
$DefaultPort = 8770
$Shortcut = Join-Path ([Environment]::GetFolderPath("CommonDesktopDirectory")) "Painel do OBS.url"

# WinSW: programa livre que faz o Windows cuidar do sistema como um serviço. O código confere se veio o arquivo certo.
$WinSWUrl = "https://github.com/winsw/winsw/releases/download/v2.12.0/WinSW-x64.exe"
$WinSWHash = "05B82D46AD331CC16BDC00DE5C6332C1EF818DF8CEEFCD49C726553209B3A0DA"

# uv: programa livre que baixa o Python e as bibliotecas. Pelo winget não dá: como administrador, ele recusa.
$UvUrl = "https://github.com/astral-sh/uv/releases/download/0.14.0/uv-x86_64-pc-windows-msvc.zip"
$UvHash = "4599E5FCAB7F4EB1C1524C2EAD0A95F825971B5D32015CDC22477193B4B7E27F"

$SystemAccount, $Admins, $Users = "*S-1-5-18", "*S-1-5-32-544", "*S-1-5-32-545"  # iguais em qualquer idioma

function Write-Step([string]$Text) { Write-Host ""; Write-Host "==> $Text" -ForegroundColor Cyan }
function Write-Ok([string]$Text) { Write-Host "    $Text" -ForegroundColor Green }
function Write-Warn([string]$Text) { Write-Host "    $Text" -ForegroundColor Yellow }

function Confirm-Yes([string]$Question, [bool]$Default) {
    $answer = (Read-Host "    $Question $(if ($Default) { '(S/n)' } else { '(s/N)' })").Trim()
    if (-not $answer) { return $Default }
    return $answer -match "^[sSyY]"
}

function Test-Admin {
    $me = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    return $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Restart-AsAdmin([string]$Script, [Collections.IDictionary]$Parameters) {
    # Abre o mesmo script em outra janela, com a permissão. O -Janela faz ela esperar um Enter antes de fechar.
    $arguments = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$Script`"", "-Janela")
    foreach ($item in $Parameters.GetEnumerator() | Where-Object { $_.Key -ne "Janela" }) {
        if ($item.Value -isnot [switch]) { $arguments += "-$($item.Key)", "`"$("$($item.Value)".TrimEnd('\'))`"" }
        elseif ($item.Value) { $arguments += "-$($item.Key)" }
    }
    try { Start-Process powershell.exe -Verb RunAs -ArgumentList $arguments }
    catch {
        Write-Host "Sem a permissão de administrador não dá para continuar." -ForegroundColor Red
        exit 1
    }
}

# ------------------------------------------------------------------ onde fica
function Get-InstalledRoot {
    # Pasta da instalação que já existe neste PC, ou vazio.
    $service = Get-CimInstance Win32_Service -Filter "Name='$ServiceId'"
    if ($null -eq $service -or $service.PathName -notmatch '^"?(.+?\.exe)') { return "" }
    return Split-Path (Split-Path $Matches[1] -Parent) -Parent
}

function Test-OwnFolder([string]$Path) {
    # A instalação muda as permissões da pasta inteira: na primeira vez, ela não pode ter nada que não seja do sistema.
    if (Test-Path "$Path\.env") { return $true }  # já instalado
    $ours = "app", "data", "media", "python", "servico", "uv"
    return -not (Get-ChildItem $Path -Force -ErrorAction SilentlyContinue | Where-Object { $_.Name -notin $ours })
}

function Get-DefaultRoot([string]$Source) {
    $parent = Split-Path $Source -Parent
    if ((Split-Path $Source -Leaf) -eq "app" -and (Test-OwnFolder $parent)) { return $parent }  # já está no lugar
    $disk = [IO.DriveInfo]::GetDrives() | Where-Object { $_.Name -eq "D:\" -and $_.DriveType -eq "Fixed" -and $_.IsReady }
    return $(if ($disk) { "D:\OBS-AGENTE" } else { "C:\OBS-AGENTE" })
}

# ------------------------------------------------------------------ programas de fora
function Save-Checked([string]$Url, [string]$File, [string]$Hash, [string]$From) {
    # Baixa só o que ainda não está aqui, e só aceita o arquivo certo.
    if ((Test-Path $File) -and (Get-FileHash $File -Algorithm SHA256).Hash -eq $Hash) { return }
    $partial, $name = "$File.parcial", (Split-Path $File -Leaf)
    if ($From) { Copy-Item $From $partial -Force }
    else {
        try { Invoke-WebRequest $Url -OutFile $partial -UseBasicParsing }
        catch { throw "Não consegui baixar o $name do GitHub ($($_.Exception.Message)). Confira a internet e tente de novo." }
    }
    if ((Get-FileHash $partial -Algorithm SHA256).Hash -ne $Hash) {
        Remove-Item $partial
        throw "O $name não veio como deveria. Tente de novo; se continuar, não use este arquivo."
    }
    Move-Item $partial $File -Force
}

function Install-WinSW([string]$Exe, [string]$From) { Save-Checked $WinSWUrl $Exe $WinSWHash $From }

function Get-Uv([string]$Folder) {
    # Fica só na pasta do sistema, sempre na versão testada, sem mexer no que o PC já tiver.
    New-Item $Folder -ItemType Directory -Force | Out-Null
    Save-Checked $UvUrl "$Folder\uv.zip" $UvHash
    Expand-Archive "$Folder\uv.zip" $Folder -Force
    return "$Folder\uv.exe"
}

# ------------------------------------------------------------------ cópia do programa
function Copy-Folder([string]$From, [string]$To, [string[]]$Except = @()) {
    # Deixa <To> igual a <From>, menos o que estiver em $Except (opções do robocopy).
    robocopy $From $To /MIR /MT /R:2 /W:2 /NFL /NDL /NJH /NJS /NP @Except | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "Não consegui copiar $From para $To. O disco está cheio, ou há um arquivo em uso." }
}

function Copy-Program([string]$Source, [string]$App) {
    # Sem mexer no Python que já está instalado lá dentro.
    if (Test-Path "$App\.git") { throw "A instalação em $App veio do git. Para atualizar, abra o ATUALIZAR dessa pasta." }
    Copy-Folder $Source $App @("/XF", ".env", "/XD", ".git", ".venv", ".pytest_cache", "__pycache__", "data", "media", "python", "servico")
    Get-ChildItem "$App\scripts\*", "$App\*.bat" | Unblock-File  # tira a marca de "veio da internet"
}

function Assert-PortFree([int]$Port) {
    $busy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $busy) { return }
    $program = (Get-Process -Id $busy.OwningProcess -ErrorAction SilentlyContinue).ProcessName
    throw "A porta $Port já está sendo usada por outro programa ($program). Rode de novo com outro número, assim: INSTALAR.bat -Porta 8771"
}

# ------------------------------------------------------------------ permissões
function Protect-Item([string]$Path, [switch]$OnlyAdmins) {
    # Só administradores mudam. Os outros usuários do PC leem (o OBS abre as páginas e as mídias), ou nem isso.
    $folder = Test-Path $Path -PathType Container
    $all, $read = $(if ($folder) { "(OI)(CI)F", "(OI)(CI)RX" } else { "F", "RX" })
    $grants = @("${SystemAccount}:$all", "${Admins}:$all")
    if (-not $OnlyAdmins) { $grants += "${Users}:$read" }
    icacls $Path /inheritance:r /grant:r $grants /Q | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Não consegui ajustar as permissões de $Path." }
}

# ------------------------------------------------------------------ .env
function Get-EnvValue([string]$File, [string]$Name) {
    if (-not (Test-Path $File)) { return "" }
    $line = [IO.File]::ReadAllLines($File) | Where-Object { $_ -match "^$Name=" } | Select-Object -First 1
    return "$line".Substring([Math]::Min("$line".Length, $Name.Length + 1)).Trim()
}

function Set-EnvValue([string]$File, [string]$Name, [string]$Value) {
    $lines = [Collections.Generic.List[string]][IO.File]::ReadAllLines($File)
    $index = $lines.FindIndex([Predicate[string]] { param($line) $line -match "^(# *)?$Name=" })
    if ($index -ge 0) { $lines[$index] = "$Name=$Value" } else { $lines.Add("$Name=$Value") }
    [IO.File]::WriteAllLines($File, $lines)  # UTF-8 sem BOM
}

function New-EnvFile([string]$Template, [string]$File, [string]$Root, [int]$Port) {
    New-Item $File -ItemType File | Out-Null
    Protect-Item $File -OnlyAdmins  # antes de a chave secreta entrar
    [IO.File]::WriteAllText($File, [IO.File]::ReadAllText($Template))
    $bytes = New-Object byte[] 48
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    Set-EnvValue $File "SECRET_KEY" ([BitConverter]::ToString($bytes).Replace("-", ""))
    Set-EnvValue $File "DATA_DIR" "$Root\data"
    Set-EnvValue $File "MEDIA_DIR" "$Root\media"
    Set-EnvValue $File "PORT" $Port
    Set-EnvValue $File "HOST" "127.0.0.1"  # só este PC, até alguém pedir para abrir para a rede
}

# ------------------------------------------------------------------ serviço
function Write-ServiceXml([string]$Template, [string]$File, [string]$Root) {
    $xml = [IO.File]::ReadAllText($Template).Replace("{{RAIZ}}", [Security.SecurityElement]::Escape($Root))
    [IO.File]::WriteAllText($File, $xml)
}

function Stop-Agent {
    $service = Get-Service $ServiceId -ErrorAction SilentlyContinue
    if ($null -eq $service -or $service.Status -eq "Stopped") { return }
    Write-Host "    Parando o sistema. Se houver notícia ou patrocinador no ar, ele volta para a câmera antes."
    Stop-Service $ServiceId -Force -WarningAction SilentlyContinue
    $service.WaitForStatus("Stopped", [TimeSpan]::FromMinutes(1))
}

# ------------------------------------------------------------------ volta atrás
function Save-Previous([string]$Root) {
    # Guarda o que funciona (programa com as dependências, .env e banco), com o sistema parado, antes de mexer nele.
    # Devolve a pasta. O nome é novo a cada vez: uma que não pôde ser devolvida nunca é coberta pela seguinte.
    $saved, $data = "$Root\anterior-$(Get-Date -Format yyyyMMdd_HHmmss)", (Get-EnvValue "$Root\.env" "DATA_DIR")
    Write-Host "    Guardando a versão que está instalada, para voltar atrás se algo falhar."
    New-Item "$saved\data" -ItemType Directory -Force | Out-Null
    try {
        Protect-Item $saved -OnlyAdmins  # a chave secreta e o banco também vão
        Copy-Folder "$Root\app" "$saved\app"
        Copy-Item "$Root\.env" $saved
        Copy-Item "$data\obs_agente.db*" "$saved\data"
    } catch {
        Remove-Item $saved -Recurse -Force -ErrorAction SilentlyContinue
        throw
    }
    return $saved
}

function Undo-Update([string]$Root, [string]$Saved, [bool]$WasRunning) {
    # Depois de uma falha: devolve o que Save-Previous guardou, liga de novo e diz o que aconteceu de verdade.
    if ($Saved) {
        try {
            Stop-Agent
            Copy-Item "$Saved\.env" "$Root\.env" -Force
            $data = Get-EnvValue "$Root\.env" "DATA_DIR"
            Remove-Item "$data\obs_agente.db*" -Force  # com os -wal e -shm, que estragariam o banco devolvido
            Copy-Item "$Saved\data\*" $data
            Copy-Folder "$Saved\app" "$Root\app"
            Write-ServiceXml "$Root\app\scripts\winsw.xml" "$Root\servico\$ServiceId.xml" $Root
        } catch {
            Write-Warn "E não consegui devolver a versão de antes: $($_.Exception.Message)"
            Write-Warn "Ela está guardada, com os dados, em $Saved. Não apague essa pasta. Reinicie o PC e rode este script de novo."
            return
        }
        Remove-Item $Saved -Recurse -Force -ErrorAction SilentlyContinue
        Write-Warn "O programa e os dados que já estavam instalados voltaram para o lugar."
    }
    if (-not $WasRunning) { return }
    Start-Service $ServiceId -ErrorAction SilentlyContinue
    $health = Get-Health (Get-EnvValue "$Root\.env" "PORT") 30
    if ($null -ne $health) { Write-Warn "O sistema está no ar de novo: versão $($health.versao)." }
    else { Write-Warn "O sistema não está respondendo. O motivo deve estar em $Root\data\logs." }
}

function Get-Health([int]$Port, [int]$Tries = 1) {
    # Resposta do sistema, ou $null se ele não respondeu.
    for ($i = 1; $i -le $Tries; $i++) {
        try { return Invoke-RestMethod "http://127.0.0.1:$Port/saude" -TimeoutSec 3 } catch { }
        if ($i -lt $Tries) { Start-Sleep -Seconds 2 }
    }
    return $null
}
