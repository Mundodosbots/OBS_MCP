<#
.SYNOPSIS
  Baixa a versão mais nova do OBS Agente e atualiza a instalação deste PC. Nada do que foi configurado se perde.

.DESCRIPTION
  Botão direito neste arquivo > "Executar com o PowerShell". A live não para: quem transmite é o OBS. O sistema fica cerca
  de um minuto fora, e por isso o script pergunta antes se o modo automático estiver ligado. Se algo falhar no meio, a
  versão que estava instalada volta, com os mesmos dados.

.PARAMETER Forcar
  Atualiza sem perguntar.
#>
[CmdletBinding()]
param(
    [switch]$Forcar,
    [switch]$Janela  # aberto pelo próprio script em outra janela: espera um Enter no fim
)

. (Join-Path $PSScriptRoot "comum.ps1")
if (-not (Test-Admin)) { Restart-AsAdmin $PSCommandPath $PSBoundParameters; exit }

$ZipUrl = "https://github.com/Mundodosbots/OBS_MCP/archive/refs/heads/main.zip"
$failed, $stopped, $saved = $false, $false, ""
try {
    $Raiz = Get-InstalledRoot
    if (-not $Raiz) { throw "O OBS Agente não está instalado neste PC. Use o instalar.ps1." }
    $App, $Zip, $Folder = "$Raiz\app", "$Raiz\atualizacao.zip", "$Raiz\atualizacao"

    $health = Get-Health (Get-EnvValue "$Raiz\.env" "PORT")
    if (-not $Forcar -and $null -ne $health -and $health.automacao -ne "DESLIGADO") {
        Write-Warn "O modo automático está em uso. Durante a atualização ele para, e só volta sozinho se estiver marcada, na tela"
        Write-Warn "Automação, a opção de religar depois que o sistema reiniciar."
        if (-not (Confirm-Yes "Atualizar agora mesmo assim?" $false)) { Write-Host "    Nada foi mudado."; exit }
    }

    Write-Step "Baixando a versão nova"
    if (Test-Path "$App\.git") {
        if (git -C $App status --porcelain --untracked-files=no) { throw "Há arquivos do programa alterados à mão em $App. Desfaça antes." }
        git -C $App fetch --quiet
        if ($LASTEXITCODE -ne 0) { throw "Não consegui falar com o GitHub. Confira a internet." }
        if ($null -ne $health -and (git -C $App rev-list --count "HEAD..@{upstream}") -eq "0") {
            Write-Ok "Este PC já está com a versão mais nova."
            exit
        }
        $stopped = $true
        Stop-Agent
        $saved = Save-Previous $Raiz
        git -C $App merge --ff-only --quiet "@{upstream}"
        if ($LASTEXITCODE -ne 0) { throw "O git não conseguiu passar para a versão nova." }
        $NewVersion = $App
    } else {
        Remove-Item $Folder -Recurse -Force -ErrorAction SilentlyContinue
        try { Invoke-WebRequest $ZipUrl -OutFile $Zip -UseBasicParsing }
        catch { throw "Não consegui baixar do GitHub ($($_.Exception.Message)). Confira a internet e tente de novo." }
        Expand-Archive $Zip $Folder
        $NewVersion = (Get-ChildItem $Folder -Directory | Select-Object -First 1).FullName
    }
    Write-Ok "Baixada."
    & "$NewVersion\scripts\instalar.ps1" -Raiz $Raiz -SemPerguntas -Guardado $saved
    $failed = $LASTEXITCODE -ne 0  # se falhou, ele mesmo já devolveu a versão de antes
} catch {
    $failed = $true
    Write-Host ""
    Write-Host "Não deu certo: $($_.Exception.Message)" -ForegroundColor Red
    if ($stopped) { Undo-Update $Raiz $saved $true }
} finally {
    if ($Folder) { Remove-Item $Zip, $Folder -Recurse -Force -ErrorAction SilentlyContinue }
    if ($Janela) { Read-Host "`nAperte Enter para fechar" | Out-Null }
}
exit [int]$failed
