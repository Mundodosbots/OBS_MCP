<#
.SYNOPSIS
  Tira o OBS Agente do Windows: o serviço, a regra do firewall e o atalho. Os dados e as mídias ficam.

.DESCRIPTION
  Botão direito neste arquivo > "Executar com o PowerShell". As cenas criadas no OBS também ficam: apague por lá, se quiser.
#>
[CmdletBinding()]
param(
    [switch]$Janela  # aberto pelo próprio script em outra janela: espera um Enter no fim
)

. (Join-Path $PSScriptRoot "comum.ps1")
if (-not (Test-Admin)) { Restart-AsAdmin $PSCommandPath $PSBoundParameters; exit }

$failed = $false
try {
    $Raiz = Get-InstalledRoot
    if (-not $Raiz) { throw "O OBS Agente não está instalado neste PC." }
    if (-not (Confirm-Yes "Tirar o OBS Agente deste PC?" $false)) { Write-Host "    Nada foi mudado."; exit }
    Stop-Agent
    sc.exe delete $ServiceId | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "O Windows não deixou tirar o serviço. Reinicie o PC e tente de novo." }
    Remove-NetFirewallRule -DisplayName $FirewallRule -ErrorAction SilentlyContinue
    Remove-Item $Shortcut -ErrorAction SilentlyContinue
    Write-Ok "Serviço, regra do firewall e atalho retirados."
    Write-Ok "Os dados, as cópias de segurança e as mídias continuam em $Raiz. Para apagar tudo, apague essa pasta."
} catch {
    $failed = $true
    Write-Host "Não deu certo: $($_.Exception.Message)" -ForegroundColor Red
} finally {
    if ($Janela) { Read-Host "`nAperte Enter para fechar" | Out-Null }
}
exit [int]$failed
