param(
    [switch]$CleanBuildCache
)

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

Write-Host "Verifica Docker Desktop..." -ForegroundColor Cyan
docker info --format "{{.ServerVersion}}" *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Errore: Docker Desktop non sembra avviato. Avvialo e riprova." -ForegroundColor Red
    exit 1
}

Write-Host "Build e riavvio container ytfetch:latest..." -ForegroundColor Cyan
docker compose up -d --build --force-recreate --remove-orphans
if ($LASTEXITCODE -ne 0) {
    Write-Host "Errore durante il build o l'avvio del container." -ForegroundColor Red
    exit $LASTEXITCODE
}

Write-Host "Rimozione vecchie immagini dangling di ytFetch..." -ForegroundColor Cyan
docker image prune -f --filter "label=app=ytfetch"

if ($CleanBuildCache) {
    Write-Host "Pulizia completa della cache BuildKit..." -ForegroundColor Cyan
    docker builder prune -f
} else {
    Write-Host "Pulizia cache BuildKit piu vecchia di 7 giorni..." -ForegroundColor Cyan
    docker builder prune -f --filter "until=168h"
}

Write-Host "`nImmagine attiva:" -ForegroundColor Green
docker images ytfetch
Write-Host "`nytFetch e attivo su http://127.0.0.1:5000" -ForegroundColor Green
