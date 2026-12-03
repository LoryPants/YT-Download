@echo off
setlocal
cd /d "%~dp0"

echo Avvio ytFetch...
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 -B -u app.py
) else (
    python -B -u app.py
)

if %errorlevel% neq 0 (
    echo.
    echo Errore durante l'avvio di ytFetch ^(codice %errorlevel%^).
    pause
)
