---
description: Regole operative, flusso Git automatico e guardrail di progetto per ytFetch
---

# Regole di Progetto — ytFetch

## 1. Commit e Push Automatici dopo Modifiche Importanti
- Dopo aver applicato e verificato modifiche importanti (nuove funzionalità, bugfix, refactoring o aggiornamenti Docker/configurazione), esegui automaticamente `git add`, `git commit` e `git push origin main` usando l'autore configurato (`LoryPants`).
- **Prima di ogni commit/push su repository pubblica**, verifica sempre che:
  - I file locali/sensibili (`cookies.txt`, `config.json`, `history.json`, `.env`) restino esclusi tramite `.gitignore` e non vengano mai messi in staging.
  - Non siano presenti percorsi personali (es. `C:\Users\<utente>\...`), credenziali o token nei file tracciati (`git diff --cached`).
  - L'intera suite di test passi prima del push.

## 2. Ambiente Python su Windows & Verifiche
- Non usare `python` nudo in PowerShell (punta allo stub WindowsApps): usa `py -3 -B` oppure il percorso dell'interprete Python 3.11.
- Verifica sintassi e test prima di ogni commit:
  - `py -3 -B -m unittest discover -s tests -v`

## 3. Docker & Storage
- Mantieni il tag fisso `ytfetch:latest` in `docker-compose.yml` e `LABEL app="ytfetch"` in `Dockerfile`, usando `.\run-docker.ps1` per evitare l'accumulo di immagini vecchie (`dangling`) su disco.
