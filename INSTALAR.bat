@echo off
rem Dois cliques aqui abrem o script de mesmo nome da pasta "scripts". Direto no .ps1 não dá: dois cliques abrem o Bloco de
rem Notas, e o "Executar com o PowerShell" do Windows 11 mais novo não deixa o script rodar.
title OBS Agente
if exist "%~dp0scripts\%~n0.ps1" goto abrir

chcp 65001 >nul
echo.
echo   Falta extrair o ZIP. Feche esta janela, clique com o botão direito no arquivo ZIP que você baixou, escolha
echo   "Extrair Tudo" e abra o %~n0 da pasta que aparecer.
echo.
pause
exit /b 1

:abrir
rem Tudo numa linha só: a atualização troca este arquivo enquanto ele roda.
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\%~n0.ps1" -Janela %* && exit /b 0 || (pause & exit /b 1)
