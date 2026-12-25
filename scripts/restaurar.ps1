<#
.SYNOPSIS
  Traz de volta os dados do OBS Agente (usuários, patrocinadores, artes, configurações, histórico) de uma cópia de segurança.

.DESCRIPTION
  Botão direito neste arquivo > "Executar com o PowerShell". Num PC novo, rode antes o instalar.ps1 e ligue no PC o disco ou
  pendrive da cópia. O script para o sistema, acha as cópias (ou você cola o endereço da pasta), pergunta qual usar, troca os
  dados e liga de novo. Os dados que estavam em uso não são apagados: ficam guardados ao lado.
#>
[CmdletBinding()]
param(
    [switch]$Janela  # aberto pelo próprio script em outra janela: espera um Enter no fim
)

. (Join-Path $PSScriptRoot "comum.ps1")
if (-not (Test-Admin)) { Restart-AsAdmin $PSCommandPath $PSBoundParameters; exit }

$failed, $stopped = $false, $false
Push-Location
try {
    $Raiz = Get-InstalledRoot
    if (-not $Raiz) { throw "O OBS Agente não está instalado neste PC. Rode antes o instalar.ps1." }
    Set-Location "$Raiz\app"
    $Python = "$Raiz\app\.venv\Scripts\python.exe"
    Stop-Agent
    $stopped = $true
    & $Python -m app restaurar --escolher
    if ($LASTEXITCODE -ne 0) { throw "Nada foi trocado. O motivo está acima." }
    if (Confirm-Yes "Usar a porta e a senha que o OBS deste PC já tem? A senha não aparece aqui." $true) {
        & $Python -m app conectar-obs
    }
    Write-Ok "Pronto. O modo automático volta desligado: ligue no painel."
} catch {
    $failed = $true
    Write-Host "Não deu certo: $($_.Exception.Message)" -ForegroundColor Red
} finally {
    if ($stopped) { Start-Service $ServiceId -ErrorAction SilentlyContinue }
    Pop-Location
    if ($Janela) { Read-Host "`nAperte Enter para fechar" | Out-Null }
}
exit [int]$failed
