<#
.SYNOPSIS
  Instala o OBS Agente neste PC (o mesmo do OBS), ou atualiza o que já está instalado. Pode rodar de novo sem medo.

.DESCRIPTION
  Botão direito neste arquivo > "Executar com o PowerShell". Ele pede a permissão de administrador sozinho.

  1. cria as pastas, com leitura para todos e mudança só para administradores (a dos dados, nem leitura); se já há uma
     versão instalada, guarda ela inteira, com o banco, e devolve tudo se algum passo daqui para a frente falhar;
  2. copia o programa para <Raiz>\app, se ele estiver em outra pasta;
  3. na primeira vez, cria o arquivo .env com uma chave secreta nova;
  4. baixa o Python 3.12 e as dependências para dentro da <Raiz>;
  5. cria ou atualiza o banco, guardando antes uma cópia dele;
  6. pergunta o usuário do painel, se usa a senha do OBS deste PC e se abre o painel para a rede;
  7. instala e liga o serviço do Windows "obs-agente";
  8. confere se ele respondeu.

.PARAMETER Raiz
  Pasta da instalação. Padrão: a que já existe ou, na primeira vez, D:\OBS-AGENTE (C:\OBS-AGENTE se não houver disco D:).

.PARAMETER Porta
  Porta do painel. Padrão: a que já está em uso ou, na primeira vez, 8770.

.PARAMETER AbrirFirewall
  Libera o painel para os outros aparelhos da rede local, sem perguntar.

.PARAMETER SemPerguntas
  Não pergunta nada (é como o atualizar.ps1 chama este script).

.PARAMETER WinSWExe
  Arquivo WinSW-x64.exe já baixado, para um PC onde o download é bloqueado.
#>
[CmdletBinding()]
param(
    [string]$Raiz = "",
    [int]$Porta = 0,
    [switch]$AbrirFirewall,
    [switch]$SemPerguntas,
    [string]$WinSWExe = "",
    [string]$Guardado = "",  # onde o atualizar.ps1 já guardou a versão anterior
    [switch]$Janela  # aberto pelo próprio script em outra janela: espera um Enter no fim
)

if (-not (Test-Path "$PSScriptRoot\comum.ps1")) {
    Read-Host "Extraia o arquivo ZIP inteiro para uma pasta e rode o instalar.ps1 de dentro dela. Aperte Enter para fechar"
    exit 1
}
. (Join-Path $PSScriptRoot "comum.ps1")
if (-not (Test-Admin)) { Restart-AsAdmin $PSCommandPath $PSBoundParameters; exit }

$failed, $restart, $saved = $false, $false, $Guardado
Push-Location
try {
    $Source = Split-Path $PSScriptRoot -Parent
    if (-not $Raiz) { $Raiz = Get-InstalledRoot }
    if (-not $Raiz) { $Raiz = Get-DefaultRoot $Source }
    $Raiz = [IO.Path]::GetFullPath($Raiz).TrimEnd("\")
    if (-not (Test-OwnFolder $Raiz)) { throw "A pasta $Raiz já tem outras coisas. Escolha uma só para o OBS Agente, com -Raiz." }
    $App, $EnvFile, $Python = "$Raiz\app", "$Raiz\.env", "$Raiz\app\.venv\Scripts\python.exe"
    if (-not $Porta) { $Porta = Get-EnvValue $EnvFile "PORT" }
    if (-not $Porta) { $Porta = $DefaultPort }
    Write-Host "OBS Agente em $Raiz" -ForegroundColor White
    $Uv = Find-Uv
    if (-not $Uv -and -not $SemPerguntas -and (Get-Command winget.exe -ErrorAction SilentlyContinue)) {
        Write-Warn "Falta neste PC o 'uv', um programa livre que baixa o Python e as outras partes do sistema."
        if (Confirm-Yes "Instalar o uv agora, pelo winget (o instalador de programas do Windows)?" $true) {
            winget.exe install --id=astral-sh.uv -e --source winget
            $Uv = Find-Uv
        }
    }
    if (-not $Uv) {
        throw "Falta o programa 'uv'. Abra o Terminal do Windows, cole este comando, aperte Enter e rode este script de novo:`n`n    winget install --id=astral-sh.uv -e`n"
    }

    Write-Step "Pastas e programa"
    $service = Get-Service $ServiceId -ErrorAction SilentlyContinue
    $restart = $saved -or ($null -ne $service -and $service.Status -ne "Stopped")
    Stop-Agent
    Assert-PortFree $Porta
    if (-not $saved -and (Test-Path $Python)) { $saved = Save-Previous $Raiz }
    foreach ($folder in "app", "data", "data\logs", "media", "python", "servico") {
        New-Item "$Raiz\$folder" -ItemType Directory -Force | Out-Null
    }
    Protect-Item $Raiz
    Protect-Item "$Raiz\data" -OnlyAdmins
    if ($Source -ne $App) { Copy-Program $Source $App }
    if (-not (Test-Path $EnvFile)) { New-EnvFile "$App\.env.example" $EnvFile $Raiz $Porta }
    Protect-Item $EnvFile -OnlyAdmins
    Set-EnvValue $EnvFile "PORT" $Porta
    Write-Ok "Prontos."

    Write-Step "Python e dependências (na primeira vez demora alguns minutos)"
    $env:UV_PYTHON_INSTALL_DIR, $env:UV_PYTHON_PREFERENCE, $env:UV_LINK_MODE = "$Raiz\python", "only-managed", "copy"
    $env:OBS_AGENTE_ENV_FILE = $EnvFile
    Set-Location $App
    & $Uv sync --locked --no-dev
    if ($LASTEXITCODE -ne 0) { throw "Não consegui instalar as dependências. Confira a internet e rode de novo." }

    Write-Step "Banco de dados"
    & $Python -m app migrar
    if ($LASTEXITCODE -ne 0) { throw "O banco não pôde ser preparado. O motivo está acima." }

    if (-not $SemPerguntas) {
        Write-Step "Usuário do painel"
        & $Python -m app criar-superadmin --se-nao-existir
        if ($LASTEXITCODE -ne 0) { throw "O usuário do painel não foi criado. Rode este script de novo." }
    }
    if ($null -eq $service -and -not $SemPerguntas) {
        Write-Step "Conexão com o OBS"
        if (Confirm-Yes "Usar a porta e a senha que o OBS deste PC já tem? A senha não aparece aqui." $true) {
            & $Python -m app conectar-obs
            if ($LASTEXITCODE -ne 0) { Write-Warn "Sem problema: dá para fazer isso depois, no painel, na tela Sistema." }
        }
    }

    Write-Step "Acesso pela rede"
    if ((Get-EnvValue $EnvFile "HOST") -eq "0.0.0.0") { $AbrirFirewall = $true }  # já estava aberto
    elseif (-not $AbrirFirewall -and -not $SemPerguntas) {
        $AbrirFirewall = Confirm-Yes "Abrir o painel também em outros computadores e celulares desta rede?" $false
    }
    if (-not $AbrirFirewall) { Write-Ok "O painel abre só neste PC." }
    else {
        Set-EnvValue $EnvFile "HOST" "0.0.0.0"
        Remove-NetFirewallRule -DisplayName $FirewallRule -ErrorAction SilentlyContinue
        New-NetFirewallRule -DisplayName $FirewallRule -Direction Inbound -Protocol TCP -LocalPort $Porta `
            -Action Allow -Profile Private | Out-Null
        Write-Ok "Porta $Porta liberada para a rede local."
        if (Get-NetConnectionProfile | Where-Object { $_.NetworkCategory -eq "Public" }) {
            Write-Warn "O Windows marcou uma das redes deste PC como Pública, e nela o painel não abre. Se for a rede da rádio,"
            Write-Warn "mude para Particular em Configurações > Rede e Internet."
        }
    }

    Write-Step "Serviço do Windows"
    $Exe = "$Raiz\servico\$ServiceId.exe"
    Install-WinSW $Exe $WinSWExe
    Write-ServiceXml "$App\scripts\winsw.xml" "$Raiz\servico\$ServiceId.xml" $Raiz
    if ($null -ne $service -and (Get-InstalledRoot) -ne $Raiz) { sc.exe delete $ServiceId | Out-Null; $service = $null; Start-Sleep -Seconds 2 }
    if ($null -eq $service) {
        & $Exe install
        if ($LASTEXITCODE -ne 0) { throw "O Windows não aceitou o serviço. Reinicie o PC e rode de novo." }
    }
    Start-Service $ServiceId
    [IO.File]::WriteAllLines($Shortcut, [string[]]("[InternetShortcut]", "URL=http://localhost:$Porta"))
    Write-Ok "Instalado: liga junto com o Windows e religa sozinho se cair."

    Write-Step "Conferindo"
    $health = Get-Health $Porta 30
    if ($null -eq $health) { throw "O sistema não respondeu em 1 minuto. O motivo deve estar em $Raiz\data\logs." }
    Write-Ok "No ar: versão $($health.versao). OBS $(if ($health.obs.conectado) { 'conectado' } else { 'ainda não conectado' })."
    if ($saved) { Remove-Item $saved -Recurse -Force -ErrorAction SilentlyContinue }
    Write-Host ""
    Write-Host "Pronto. Abra o atalho 'Painel do OBS' na área de trabalho (ou http://localhost:$Porta) e siga os 'Primeiros passos'." `
        -ForegroundColor White
    if ($AbrirFirewall) {
        $addresses = Get-NetIPConfiguration | Where-Object { $_.IPv4DefaultGateway } | ForEach-Object { $_.IPv4Address.IPAddress }
        foreach ($address in $addresses) { Write-Host "Nos outros aparelhos da rede: http://${address}:$Porta" }
    }
} catch {
    $failed = $true
    Write-Host ""
    Write-Host "Não deu certo: $($_.Exception.Message)" -ForegroundColor Red
    Undo-Update $Raiz $saved $restart
} finally {
    Pop-Location
    if ($Janela) { Read-Host "`nAperte Enter para fechar" | Out-Null }
}
exit [int]$failed
