# ytFetch

**ytFetch** è un'applicazione web moderna in **100% Python** (basata su **NiceGUI** e **yt-dlp**) per scaricare audio da YouTube e YouTube Music in modo rapido, ordinato e personalizzabile, accessibile sia dal browser del PC che da smartphone sulla stessa rete locale.

## Funzionalità principali

- **Interfaccia moderna Dark-Mode**: UI reattiva in Python con anteprima del brano o della playlist, controlli rapidi e finestra informativa per l'accesso da rete locale.
- **Destinazione flessibile a runtime**: scegli direttamente dalla UI se salvare i brani **Sul PC**, inviarli **Su questo dispositivo** (download diretto nel browser come file audio o ZIP per le playlist), oppure **Entrambi**.
- **Selezione dinamica della cartella**: esplora dischi e cartelle direttamente dal browser, usa le scorciatoie rapide (*Musica*, *Download*, *Desktop*, *Home*), passa con un click tra le **cartelle recenti** e crea nuove sottocartelle al volo.
- **Progresso live e Cronologia**: barra di avanzamento in tempo reale con velocità, ETA, contatore brani nelle playlist, tasto **Annulla** e cronologia persistente (`history.json`).
- **Player Audio integrato e leggero**: scheda dedicata con streaming nativo browser (zero decodifica lato server), cambio dinamico della cartella, coda di riproduzione, preferiti, ricerca, ordinamento (*Alfabetico*, *Artista*, *Durata*, *Recenti*), `-10s`/`+10s`, shuffle e ripeti.
- **Autenticazione & Protezione Filesystem**: accesso protetto da login per tutti i dispositivi; la creazione e gestione degli utenti è consentita **solo da `localhost`** (`127.0.0.1`), mentre il selettore cartelle e il Player sono confinati esclusivamente alla cartella **Musica** e alle sue sottocartelle.
- **Impostazioni Avanzate** (salvate automaticamente in `config.json`):
  - **Audio & Formato**: scelta tra `MP3`, `M4A (AAC)`, `Opus`, `FLAC (Lossless)` e `WAV`, con selezione del bitrate (`128`, `192`, `256`, `320 kbps` o *Migliore disponibile*).
  - **Playlist & Mix**: modalità *Brano singolo* oppure *Intera Playlist / Mix*, con creazione automatica di una sottocartella dedicata e limite massimo di brani scaricabili.
  - **Metadati & Copertina**: incorporamento dei tag ID3/metadati, copertina album e ritaglio automatico in formato quadrato `1:1`.
  - **File & Rete (`yt-dlp`)**: preset e template personalizzati per il nome file, salto dei file già scaricati, nomi file solo ASCII, supporto a `cookies.txt`, selezione *YouTube Player Client*, chunk anti-throttling e retry configurabili.
- **API REST integrate**: endpoint `GET /info` e `GET /download` compatibili con scorciatoie da smartphone e automazioni.

---

## Get Started

Puoi avviare **ytFetch** tramite **Docker** (consigliato per avere già `ffmpeg` e tutte le dipendenze isolate) oppure direttamente con **Python** in locale.

### Opzione 1: Avvio rapido con Docker (Consigliato)

#### Prerequisiti
- [Docker Desktop](https://www.docker.com/products/docker-desktop/) avviato.

#### 1. Avvia con lo script automatico (evita accumulo su disco)
Nella cartella del progetto esegui:

```powershell
.\run-docker.ps1
```

Lo script ricostruisce l'immagine `ytfetch:latest`, ricrea il container e rimuove automaticamente le vecchie immagini rimaste inutilizzate.  
Per pulire anche tutta la cache di build Docker:

```powershell
.\run-docker.ps1 -CleanBuildCache
```

*(In alternativa puoi usare direttamente `docker compose up -d --build`.)*

#### 2. Apri l'interfaccia
Una volta avviato, apri il browser su:
- **Locale (PC):** `http://127.0.0.1:5000`
- **Da smartphone (stessa Wi-Fi):** clicca sull'icona Wi-Fi nell'header dell'app per leggere l'URL di rete (es. `http://192.168.x.x:5000`).

#### Personalizzare la cartella Musica e i cookies su Docker
In `docker-compose.yml` i volumi predefiniti sono:
- `./downloads:/downloads` — cartella in cui vengono salvati i brani (puoi sostituirla, ad esempio, con `C:\Users\<TUO_UTENTE>\Music:/downloads`).
- `./docker-data:/data` — conserva `config.json` e la cronologia (`history.json`) tra un riavvio e l'altro. Per usare `cookies.txt` nel container, copia il file in `./docker-data/cookies.txt` e attiva l'opzione nelle *Impostazioni Avanzate*.

---

### Opzione 2: Avvio locale con Python

#### Prerequisiti
- **Python 3.11+**
- **FFmpeg** installato e disponibile nel `PATH` di sistema

#### 1. Installa le dipendenze
```powershell
pip install -r requirements.txt
```

#### 2. Avvia l'applicazione
Su Windows:
```powershell
py -3 -B -u app.py
```
*(In alternativa puoi avviare direttamente `.\start-ytfetch.bat`; su Linux/macOS usa `python3 -B -u app.py`.)*

- `-3`: forza Python 3 tramite il Python Launcher di Windows (evita lo stub di Microsoft Store).
- `-B`: disabilita la generazione di `__pycache__` e file `.pyc`.
- `-u`: disabilita il buffering di `stdout`/`stderr` per vedere i log nel terminale in tempo reale.

#### 3. Apri l'interfaccia
Apri il browser su **`http://127.0.0.1:5000`** oppure usa l'indirizzo di rete locale stampato nel terminale all'avvio.

---

## API per scorciatoie e automazioni

- **Metadati (JSON):**
  ```text
  GET http://<HOST>:5000/info?url=<URL_YOUTUBE>
  ```
- **Download immediato (JSON o file diretto):**
  ```text
  GET http://<HOST>:5000/download?url=<URL_YOUTUBE>
  ```
  Parametri query opzionali per `/download` (richiede sessione o HTTP Basic Auth `Authorization: Basic ...`):
  - `folder`: sovrascrive temporaneamente la cartella di destinazione (solo dentro `Musica`).
  - `playlist`: `true` oppure `false` per forzare la modalità playlist o brano singolo.
  - `delivery`: `local` (risposta JSON su disco), `client` (restituisce direttamente il file audio/ZIP al dispositivo) oppure `both` (salva su PC e invia al dispositivo).

---

## Variabili d'ambiente

| Variabile | Default | Descrizione |
| :--- | :--- | :--- |
| `YTFETCH_DOWNLOAD_DIR` | Cartella Musica locale (`/downloads` in Docker) | Cartella predefinita dei download |
| `YTFETCH_DATA_DIR` | Directory del progetto (`/data` in Docker) | Directory in cui salvare `config.json`, `history.json`, `player_state.json` e `users.json` |
| `YTFETCH_COOKIES_PATH` | `cookies.txt` in `DATA_DIR` o root | Percorso esplicito al file `cookies.txt` |
| `YTFETCH_HOST` | `0.0.0.0` | Indirizzo di ascolto del server |
| `YTFETCH_PORT` | `5000` | Porta HTTP del server |

---

## Struttura del progetto

- `app.py` — Applicazione web NiceGUI e API `/info`, `/download`
- `auth.py` — Autenticazione utenti, sessioni firmate HMAC e blocco gestione utenti a solo `localhost`
- `config.py` — Gestione e persistenza delle impostazioni (`config.json`) e della cronologia (`history.json`)
- `downloader.py` — Motore `yt-dlp` con progress hook, annullamento e supporto playlist
- `folder_picker.py` — Selettore cartelle interattivo integrato nella UI
- `player.py` — Motore leggero del Player Audio (scansione cartelle, cache metadati ed estrazione copertine)
- `Dockerfile`, `docker-compose.yml`, `.dockerignore`, `run-docker.ps1` — Configurazione Docker e rebuild con pulizia automatica
- `tests/test_ytfetch.py` — Suite di unit test

## Test

```powershell
py -3 -B -m unittest discover -s tests -v
```
