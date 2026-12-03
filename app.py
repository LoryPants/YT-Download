"""ytFetch - Modern YouTube Audio Downloader powered by NiceGUI and yt-dlp."""

from __future__ import annotations

import asyncio
import ctypes
import json
import mimetypes
import os
import random
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from datetime import datetime
from typing import Any

from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from nicegui import Client, app, ui
from starlette.background import BackgroundTask

from auth import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    authenticate_user,
    create_session_token,
    create_user,
    delete_user,
    get_authenticated_user,
    has_any_users,
    is_localhost_request,
    list_users,
)
from config import (
    AUDIO_FORMATS,
    AUDIO_QUALITIES,
    DELIVERY_MODES,
    FILENAME_TEMPLATES,
    HISTORY_MAX_ITEMS,
    LOSSLESS_FORMATS,
    PLAYER_CLIENTS,
    THUMBNAIL_SUPPORTED_FORMATS,
    DownloadSettings,
    clamp_to_music_root,
    clear_history,
    cookies_file_exists,
    get_music_root,
    is_path_within_root,
    load_history,
    load_player_state,
    load_settings,
    reset_settings,
    resolve_safe_music_path,
    save_history,
    save_player_state,
    save_settings,
)
from downloader import (
    DownloadResult,
    download_audio,
    fetch_media_info,
    prepare_client_artifact,
    url_has_playlist_param,
)
from folder_picker import FolderPickerDialog
from player import (
    AudioTrack,
    extract_track_artwork,
    filter_tracks,
    scan_audio_folder,
    sort_tracks,
)

DOWNLOAD_HISTORY: list[dict[str, Any]] = load_history()
HISTORY_LOCK = threading.Lock()
CLIENT_FILE_TTL_SECONDS = 1200  # 20 minutes
PENDING_CLIENT_FILES: dict[str, dict[str, Any]] = {}
CLIENT_FILES_LOCK = threading.Lock()
PLAYER_TRACK_MAP: dict[str, str] = {}
PLAYER_TRACKS_LOCK = threading.Lock()
LOG_LOCK = threading.Lock()


def _parse_device_label(user_agent: str | None) -> str:
    """Extract a concise device/browser label from an HTTP User-Agent string."""
    ua = (user_agent or "").strip()
    if not ua:
        return "Unknown"
    low = ua.lower()

    if "iphone" in low:
        os_name = "iPhone"
    elif "ipad" in low:
        os_name = "iPad"
    elif "android" in low:
        os_name = "Android"
    elif "windows" in low:
        os_name = "Windows"
    elif "mac os x" in low or "macintosh" in low:
        os_name = "macOS"
    elif "linux" in low:
        os_name = "Linux"
    else:
        os_name = "Device"

    if "shortcuts" in low or "cfnetwork" in low:
        client_name = "Shortcuts"
    elif "curl/" in low:
        return "curl"
    elif "python" in low or "httpx" in low or "aiohttp" in low:
        return "Python-Client"
    elif "edg/" in low or "edga/" in low or "edgios/" in low:
        client_name = "Edge"
    elif "crios/" in low or "chrome/" in low:
        client_name = "Chrome"
    elif "fxios/" in low or "firefox/" in low:
        client_name = "Firefox"
    elif "safari/" in low:
        client_name = "Safari"
    else:
        return os_name

    return f"{os_name} ({client_name})"


def _extract_client_info(
    request: Request | None,
    client_id: str | None = None,
    username: str | None = None,
) -> dict[str, str]:
    """Build client IP, device label, authenticated user, and short session ID from a request."""
    ip = "unknown"
    user_agent = ""
    if request is not None:
        try:
            xff = request.headers.get("x-forwarded-for", "")
            if xff:
                ip = xff.split(",")[0].strip() or "unknown"
            elif request.client is not None and request.client.host:
                ip = str(request.client.host)
            user_agent = request.headers.get("user-agent", "")
        except Exception:
            pass

    device = _parse_device_label(user_agent)
    short_id = client_id[:8] if client_id else "api"
    user_part = f"user:{username} | " if username else ""
    return {
        "ip": ip,
        "device": device,
        "id": short_id,
        "username": username or "",
        "label": f"{user_part}{ip} | {device} | id:{short_id}",
    }


def _log_event(tag: str, client_info: dict[str, str], message: str) -> None:
    """Print a structured, thread-safe activity line to the server terminal."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    who = client_info.get("label") or "unknown"
    with LOG_LOCK:
        print(f"[{ts}] [{tag:<8}] {who} -> {message}", flush=True)


def get_lan_ip() -> str:
    """Detect the local LAN IP address for smartphone/network access."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        return sock.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        sock.close()


def _is_interactive_windows_desktop() -> bool:
    """Return True if the process is running on the visible Windows Default desktop."""
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hdesk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        if not hdesk:
            return True
        buf = ctypes.create_unicode_buffer(256)
        needed = ctypes.c_uint()
        # UOI_NAME = 2
        if user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            return buf.value.strip().lower() == "default"
    except Exception:
        return True
    return True


def _open_folder_in_explorer(path: str) -> tuple[bool, str]:
    """Open the given Music folder in Windows File Explorer when running in an interactive desktop."""
    if not path or not str(path).strip():
        return False, "Nessuna cartella configurata."
    safe_path, err = resolve_safe_music_path(path)
    if err or not safe_path:
        return False, err or "Accesso consentito solo alla cartella Musica."
    abs_path = os.path.abspath(safe_path)
    try:
        os.makedirs(abs_path, exist_ok=True)
        if os.name != "nt":
            return False, f"Apertura Esplora File disponibile solo su Windows locale. Percorso: {abs_path}"
        if not _is_interactive_windows_desktop():
            return (
                False,
                "Server avviato in sessione isolata: avvia ytFetch dal tuo terminale o con start-ytfetch.bat per aprire Esplora File di Windows.",
            )
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 1  # SW_SHOWNORMAL
        try:
            subprocess.Popen(
                ["explorer.exe", abs_path],
                startupinfo=si,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        except Exception:
            os.startfile(abs_path)  # type: ignore[attr-defined]
        return True, f"Cartella aperta: {abs_path}"
    except Exception as exc:
        return False, f"Impossibile aprire la cartella: {exc}"


_NATIVE_PICKER_SCRIPT = (
    "import sys, tkinter as tk; from tkinter import filedialog; "
    "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
    "p = filedialog.askdirectory(initialdir=sys.argv[1] if len(sys.argv) > 1 else '', "
    "title='Seleziona cartella dentro Musica'); "
    "print(p or '', end=''); r.destroy()"
)


def _pick_folder_native_windows(initial_dir: str) -> tuple[str | None, str | None]:
    """Open native Windows folder dialog confined to Music root via isolated tkinter subprocess."""
    if os.name != "nt":
        return None, "Selettore nativo disponibile solo su Windows locale."
    if not _is_interactive_windows_desktop():
        return (
            None,
            "Server avviato in sessione isolata: avvia ytFetch con start-ytfetch.bat per usare la finestra nativa di Windows.",
        )
    music_root = get_music_root()
    try:
        os.makedirs(music_root, exist_ok=True)
    except OSError:
        pass
    target_init = clamp_to_music_root(initial_dir, music_root)
    if not os.path.isdir(target_init):
        target_init = music_root
    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", _NATIVE_PICKER_SCRIPT, target_init],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            err = (proc.stderr or "").strip() or "Errore durante l'apertura della finestra Windows."
            return None, err
        selected = (proc.stdout or "").strip()
        if not selected:
            return None, None
        safe_selected, err = resolve_safe_music_path(selected, music_root)
        if err or not safe_selected:
            return None, err
        return safe_selected, None
    except Exception as exc:
        return None, f"Impossibile aprire la finestra di selezione Windows: {exc}"


def _cleanup_temp_dir(path: str | None) -> None:
    """Safely remove a temporary directory without touching permanent folders."""
    if path and os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)


def _cleanup_many_dirs(paths: list[str]) -> None:
    """Remove multiple temporary directories."""
    for path in paths:
        _cleanup_temp_dir(path)


def _cleanup_expired_client_files(force_all: bool = False) -> None:
    """Purge expired (or all) temporary client-delivery tokens and temp folders."""
    now = time.time()
    dirs_to_remove: list[str] = []
    with CLIENT_FILES_LOCK:
        expired_tokens = [
            tok
            for tok, entry in PENDING_CLIENT_FILES.items()
            if force_all or (now - float(entry.get("created_at", 0.0))) > CLIENT_FILE_TTL_SECONDS
        ]
        for tok in expired_tokens:
            entry = PENDING_CLIENT_FILES.pop(tok, None)
            if entry:
                dirs_to_remove.extend(entry.get("temp_dirs") or [])
    _cleanup_many_dirs(dirs_to_remove)


def _register_client_artifact(
    artifact_path: str,
    filename: str,
    temp_dirs: list[str] | None = None,
) -> str:
    """Register an audio/ZIP file for browser download via /api/file/{token}."""
    _cleanup_expired_client_files()
    token = secrets.token_urlsafe(24)
    with CLIENT_FILES_LOCK:
        PENDING_CLIENT_FILES[token] = {
            "path": os.path.abspath(artifact_path),
            "filename": filename,
            "temp_dirs": [d for d in (temp_dirs or []) if d],
            "created_at": time.time(),
        }
    return token


@app.on_shutdown
def _on_app_shutdown() -> None:
    """Remove any temporary client download directories on server shutdown."""
    _cleanup_expired_client_files(force_all=True)


def _record_history(
    title: str,
    audio_format: str,
    download_dir: str,
    status: str,
    is_playlist: bool = False,
    total_count: int = 1,
    error: str | None = None,
    delivery_mode: str = "local",
    download_token: str | None = None,
    download_filename: str | None = None,
) -> None:
    """Prepend a download entry and persist history to disk."""
    entry = {
        "title": title or "Senza titolo",
        "format": audio_format.upper(),
        "download_dir": download_dir,
        "status": status,
        "is_playlist": is_playlist,
        "total_count": total_count,
        "error": error,
        "delivery_mode": delivery_mode,
        "download_token": download_token,
        "download_filename": download_filename,
        "timestamp": datetime.now().strftime("%d/%m/%Y %H:%M"),
    }
    with HISTORY_LOCK:
        DOWNLOAD_HISTORY.insert(0, entry)
        if len(DOWNLOAD_HISTORY) > HISTORY_MAX_ITEMS:
            del DOWNLOAD_HISTORY[HISTORY_MAX_ITEMS:]
        save_history(DOWNLOAD_HISTORY)


# ---------------------------------------------------------------------------
# Backward-compatible REST endpoints for network/shortcut usage
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Authentication & Localhost-Only User Management Endpoints
# ---------------------------------------------------------------------------


@app.post("/api/auth/login")
async def api_auth_login(request: Request) -> JSONResponse:
    """Authenticate user credentials and issue an HttpOnly signed session cookie."""
    client_info = _extract_client_info(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Richiesta JSON non valida."}, status_code=400)

    username = str((body or {}).get("username") or "").strip()
    password = str((body or {}).get("password") or "")
    authed = authenticate_user(username, password)
    if not authed:
        _log_event("AUTH-ERR", client_info, f"Login fallito per '{username or '?'}'")
        return JSONResponse({"error": "Credenziali non valide."}, status_code=401)

    token = create_session_token(authed)
    _log_event("AUTH-OK", _extract_client_info(request, username=authed), "Accesso effettuato")
    resp = JSONResponse({"success": True, "username": authed}, status_code=200)
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return resp


@app.post("/api/auth/logout")
async def api_auth_logout(request: Request) -> JSONResponse:
    """Clear the session cookie."""
    user = get_authenticated_user(request)
    _log_event("LOGOUT", _extract_client_info(request, username=user), "Sessione chiusa")
    resp = JSONResponse({"success": True}, status_code=200)
    resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return resp


@app.get("/api/auth/users")
async def api_auth_list_users(request: Request) -> JSONResponse:
    """List configured usernames (strictly localhost-only)."""
    if not is_localhost_request(request):
        return JSONResponse({"error": "Gestione utenze consentita solo da localhost."}, status_code=403)
    return JSONResponse({"users": list_users()}, status_code=200)


@app.post("/api/auth/users")
async def api_auth_create_user(request: Request) -> JSONResponse:
    """Create a new user account (strictly localhost-only)."""
    client_info = _extract_client_info(request)
    if not is_localhost_request(request):
        _log_event("AUTH-BLK", client_info, "Tentativo creazione utente da remoto bloccato")
        return JSONResponse({"error": "La creazione delle utenze è consentita solo da localhost."}, status_code=403)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Richiesta JSON non valida."}, status_code=400)

    username = str((body or {}).get("username") or "").strip()
    password = str((body or {}).get("password") or "")
    auto_login = bool((body or {}).get("auto_login", False))

    ok, msg = create_user(username, password)
    if not ok:
        return JSONResponse({"error": msg}, status_code=400)

    _log_event("USER-ADD", client_info, f"Creato utente '{username}'")
    resp = JSONResponse({"success": True, "message": msg, "username": username}, status_code=201)
    if auto_login:
        token = create_session_token(username)
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            path="/",
        )
    return resp


@app.delete("/api/auth/users/{username}")
async def api_auth_delete_user(username: str, request: Request) -> JSONResponse:
    """Delete an existing user account (strictly localhost-only)."""
    client_info = _extract_client_info(request)
    if not is_localhost_request(request):
        _log_event("AUTH-BLK", client_info, f"Tentativo eliminazione utente '{username}' da remoto bloccato")
        return JSONResponse({"error": "La gestione delle utenze è consentita solo da localhost."}, status_code=403)

    ok, msg = delete_user(username)
    if not ok:
        return JSONResponse({"error": msg}, status_code=400)
    _log_event("USER-DEL", client_info, f"Eliminato utente '{username}'")
    return JSONResponse({"success": True, "message": msg}, status_code=200)


@app.get("/api/player/stream/{track_id}")
async def api_player_stream(track_id: str, request: Request):
    """Stream a local audio track (authenticated & Music-confined) with HTTP Range support."""
    user = get_authenticated_user(request)
    if not user:
        return JSONResponse({"error": "Autenticazione richiesta."}, status_code=401)
    client_info = _extract_client_info(request, username=user)
    with PLAYER_TRACKS_LOCK:
        file_path = PLAYER_TRACK_MAP.get(track_id)

    if not file_path or not os.path.isfile(file_path):
        return JSONResponse({"error": "Brano non trovato."}, status_code=404)
    if not is_path_within_root(file_path, get_music_root()):
        return JSONResponse({"error": "Accesso consentito solo alla cartella Musica."}, status_code=403)

    _log_event("PLAY", client_info, f"Stream '{os.path.basename(file_path)}'")
    media_type = mimetypes.guess_type(file_path)[0] or "audio/mpeg"
    return FileResponse(path=file_path, media_type=media_type)


@app.get("/api/player/artwork/{track_id}")
async def api_player_artwork(track_id: str, request: Request):
    """Extract and serve embedded track artwork on demand (authenticated & Music-confined)."""
    user = get_authenticated_user(request)
    if not user:
        return JSONResponse({"error": "Autenticazione richiesta."}, status_code=401)
    with PLAYER_TRACKS_LOCK:
        file_path = PLAYER_TRACK_MAP.get(track_id)

    if not file_path or not os.path.isfile(file_path):
        return JSONResponse({"error": "Artwork non disponibile."}, status_code=404)
    if not is_path_within_root(file_path, get_music_root()):
        return JSONResponse({"error": "Accesso consentito solo alla cartella Musica."}, status_code=403)

    extracted = await asyncio.to_thread(extract_track_artwork, file_path)
    if not extracted:
        return JSONResponse({"error": "Nessuna copertina incorporata."}, status_code=404)

    img_bytes, mime = extracted
    return Response(
        content=img_bytes,
        media_type=mime,
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/api/file/{token}")
async def api_serve_client_file(token: str, request: Request):
    """Serve a prepared audio file or playlist ZIP for authenticated client download."""
    user = get_authenticated_user(request)
    if not user:
        return JSONResponse({"error": "Autenticazione richiesta."}, status_code=401)
    client_info = _extract_client_info(request, username=user)
    _cleanup_expired_client_files()
    with CLIENT_FILES_LOCK:
        entry = PENDING_CLIENT_FILES.get(token)

    if not entry or not os.path.isfile(entry["path"]):
        _log_event("SERVE-404", client_info, f"File scaduto o non trovato (token={token[:8]})")
        return JSONResponse({"error": "File non più disponibile o scaduto."}, status_code=404)

    _log_event("SERVE", client_info, f"Invio file '{entry['filename']}'")
    media_type = mimetypes.guess_type(entry["filename"])[0] or "application/octet-stream"
    return FileResponse(
        path=entry["path"],
        filename=entry["filename"],
        media_type=media_type,
    )


@app.get("/info")
async def api_info(request: Request, url: str | None = None) -> JSONResponse:
    """Return video or playlist metadata as JSON (authenticated)."""
    user = get_authenticated_user(request)
    if not user:
        return JSONResponse({"error": "Autenticazione richiesta."}, status_code=401)
    client_info = _extract_client_info(request, username=user)
    if not url or not url.strip():
        return JSONResponse({"error": "No 'url' query parameter provided."}, status_code=400)

    settings = load_settings()
    try:
        info = await asyncio.to_thread(fetch_media_info, url.strip(), settings)
        _log_event("API-INFO", client_info, f"'{info.get('title')}' ({url.strip()})")
        return JSONResponse(info, status_code=200)
    except Exception as exc:
        _log_event("ERROR", client_info, f"API /info fallita ({url.strip()}): {exc}")
        return JSONResponse({"error": str(exc)}, status_code=500)


@app.get("/download")
async def api_download(
    request: Request,
    url: str | None = None,
    folder: str | None = None,
    playlist: str | None = None,
    delivery: str | None = None,
):
    """Download audio locally (confined to Music) and/or stream to authenticated client."""
    user = get_authenticated_user(request)
    if not user:
        return JSONResponse({"error": "Autenticazione richiesta."}, status_code=401)
    client_info = _extract_client_info(request, username=user)
    if not url or not url.strip():
        return JSONResponse({"error": "No 'url' query parameter provided."}, status_code=400)

    music_root = get_music_root()
    settings = load_settings()
    settings.download_dir = clamp_to_music_root(settings.download_dir, music_root)
    if folder and folder.strip():
        safe_folder, folder_err = resolve_safe_music_path(folder.strip(), music_root)
        if folder_err or not safe_folder:
            return JSONResponse({"error": folder_err or "Cartella fuori da Musica."}, status_code=403)
        settings.download_dir = safe_folder
    if playlist is not None:
        lowered = playlist.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            settings.download_playlist = True
        elif lowered in {"false", "0", "no", "off"}:
            settings.download_playlist = False

    delivery_mode = (delivery or "").strip().lower()
    if delivery_mode not in DELIVERY_MODES:
        delivery_mode = settings.delivery_mode

    dl_temp_dir: str | None = None
    exec_settings = settings
    if delivery_mode == "client":
        dl_temp_dir = tempfile.mkdtemp(prefix="ytfetch_api_")
        exec_settings = replace(settings, download_dir=dl_temp_dir, skip_existing=False)

    kind = "playlist" if exec_settings.download_playlist else "singolo"
    _log_event("API-DL", client_info, f"Avvio ({delivery_mode}, {exec_settings.audio_format.upper()}, {kind}) | {url.strip()}")

    result = await asyncio.to_thread(download_audio, url.strip(), exec_settings)
    if result.success:
        if delivery_mode in ("client", "both"):
            try:
                artifact_path, filename, zip_temp_dir = await asyncio.to_thread(
                    prepare_client_artifact,
                    result.files,
                    result.title,
                )
            except Exception as exc:
                _cleanup_temp_dir(dl_temp_dir)
                _log_event("ERROR", client_info, f"Packaging fallito: {exc}")
                return JSONResponse({"error": str(exc)}, status_code=500)

            cleanup_dirs = [d for d in (dl_temp_dir, zip_temp_dir) if d]
            _record_history(
                title=result.title,
                audio_format=settings.audio_format,
                download_dir="Dispositivo client" if delivery_mode == "client" else result.download_dir,
                status="success",
                is_playlist=result.is_playlist,
                total_count=result.total_count,
                delivery_mode=delivery_mode,
            )
            _log_event("DONE", client_info, f"'{result.title}' -> inviato al client '{filename}'")
            media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            return FileResponse(
                path=artifact_path,
                filename=filename,
                media_type=media_type,
                background=BackgroundTask(_cleanup_many_dirs, cleanup_dirs) if cleanup_dirs else None,
            )

        _record_history(
            title=result.title,
            audio_format=settings.audio_format,
            download_dir=result.download_dir,
            status="success",
            is_playlist=result.is_playlist,
            total_count=result.total_count,
            delivery_mode="local",
        )
        _log_event("DONE", client_info, f"'{result.title}' -> salvato in '{result.download_dir}'")
        return JSONResponse(
            {
                "success": True,
                "message": f"Download completato in {result.download_dir}",
                "title": result.title,
                "files": result.files,
                "path": result.files[0] if result.files else result.download_dir,
                "is_playlist": result.is_playlist,
                "total_count": result.total_count,
            },
            status_code=200,
        )

    _cleanup_temp_dir(dl_temp_dir)
    _log_event("ERROR", client_info, f"API /download fallita: {result.error}")
    _record_history(
        title=result.title or url.strip(),
        audio_format=settings.audio_format,
        download_dir="Dispositivo client" if delivery_mode == "client" else result.download_dir,
        status="error",
        error=result.error,
        delivery_mode=delivery_mode,
    )
    return JSONResponse({"error": result.error or "Failed to download the audio file."}, status_code=500)


# ---------------------------------------------------------------------------
# NiceGUI Web Application
# ---------------------------------------------------------------------------

YTFETCH_UI_COLORS: dict[str, str] = {
    "primary": "#FF4757",
    "secondary": "#1F2433",
    "accent": "#FF6B81",
    "dark": "#0E1015",
    "dark_page": "#050507",
    "positive": "#2ED573",
    "negative": "#FF4757",
    "warning": "#FFA502",
    "info": "#3742FA",
}

YTFETCH_HEAD_HTML = """
<meta name="theme-color" content="#050507">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<style>
    html, body {
        background-color: #050507 !important;
        overflow-x: hidden;
        -webkit-tap-highlight-color: transparent;
    }

    /* Responsive visibility helpers immune to Quasar's `.hidden { display: none !important; }` */
    .ytf-desktop-flex { display: none !important; }
    .ytf-desktop-block { display: none !important; }
    .ytf-desktop-inline { display: none !important; }
    .ytf-mobile-only { display: flex !important; }

    @media (min-width: 640px) {
        .ytf-desktop-flex { display: flex !important; }
        .ytf-desktop-block { display: block !important; }
        .ytf-desktop-inline { display: inline-flex !important; }
        .ytf-mobile-only { display: none !important; }
    }

    /* Segmented toggle controls with crisp gaps, pill borders, and single-line labels */
    .ytf-segmented {
        background: #06070A !important;
        border: 1px solid #2C3344 !important;
        border-radius: 10px !important;
        padding: 4px !important;
        gap: 6px !important;
        box-shadow: inset 0 1px 3px rgba(0, 0, 0, 0.7);
    }
    .ytf-segmented .q-btn {
        border-radius: 7px !important;
        border: 1px solid #353D50 !important;
        background: #141824 !important;
        color: #D1D5DB !important;
        font-weight: 600 !important;
        white-space: nowrap !important;
        min-height: 36px !important;
        padding: 0 14px !important;
        transition: all 0.15s ease;
    }
    .ytf-segmented .q-btn:hover {
        background: #1E2434 !important;
        border-color: #52607D !important;
        color: #FFFFFF !important;
    }
    .ytf-segmented .q-btn.bg-primary {
        background: #FF4757 !important;
        border-color: #FF7B89 !important;
        color: #FFFFFF !important;
        box-shadow: 0 0 12px rgba(255, 71, 87, 0.42) !important;
    }
    .ytf-segmented .q-btn::before {
        box-shadow: none !important;
    }

    /* Pronounced, tactile buttons */
    .ytf-btn-primary {
        background: #FF4757 !important;
        border: 1px solid #FF7B89 !important;
        color: #FFFFFF !important;
        font-weight: 700 !important;
        box-shadow: 0 2px 12px rgba(255, 71, 87, 0.35) !important;
    }
    .ytf-btn-primary:hover {
        background: #FF5C6B !important;
        border-color: #FF99A4 !important;
    }
    .ytf-btn-action {
        background: #171C28 !important;
        border: 1px solid #3C465C !important;
        color: #F3F4F6 !important;
        font-weight: 600 !important;
    }
    .ytf-btn-action:hover {
        background: #22293A !important;
        border-color: #5A6887 !important;
    }
    .ytf-btn-amber {
        background: #231C0F !important;
        border: 1px solid #B57E1D !important;
        color: #FCD34D !important;
        font-weight: 600 !important;
    }
    .ytf-btn-amber:hover {
        background: #302614 !important;
        border-color: #D99B29 !important;
    }
    .ytf-btn-danger {
        background: #241016 !important;
        border: 1px solid #B93848 !important;
        color: #FF8A96 !important;
        font-weight: 600 !important;
    }
    .ytf-btn-danger:hover {
        background: #33151E !important;
        border-color: #E04B5E !important;
    }
    .ytf-btn-icon {
        background: #141824 !important;
        border: 1px solid #2F3749 !important;
        color: #E5E7EB !important;
    }
    .ytf-btn-icon:hover {
        background: #1F2536 !important;
        border-color: #4E5A75 !important;
    }
    .ytf-chip {
        background: #141824 !important;
        border: 1px solid #353D50 !important;
        color: #D1D5DB !important;
        font-weight: 500 !important;
    }
    .ytf-chip:hover {
        background: #1E2434 !important;
        border-color: #52607D !important;
    }

    /* Active tab pill + dark recessed outlined inputs */
    .ytf-tabs .q-tab--active {
        background: rgba(255, 71, 87, 0.14) !important;
        border-radius: 6px;
    }
    .q-field--outlined .q-field__control {
        background: #07080B !important;
    }
    .q-field--outlined .q-field__control::before {
        border-color: #343C4F !important;
    }
    .q-field--outlined:hover .q-field__control::before {
        border-color: #505D78 !important;
    }
</style>
"""


@ui.page("/login")
def login_page(client: Client):
    """Render login / localhost-only initial user setup page."""
    if get_authenticated_user(client.request):
        return RedirectResponse("/", status_code=302)

    ui.colors(**YTFETCH_UI_COLORS)
    ui.dark_mode(True)
    ui.add_head_html(YTFETCH_HEAD_HTML)
    ui.query("body").classes("bg-[#050507] text-gray-100 overflow-x-hidden")

    is_local = is_localhost_request(client.request)
    users_exist = has_any_users()

    with ui.column().classes("w-full min-h-screen items-center justify-center p-4"):
        with ui.card().classes("w-full max-w-md bg-[#0E1015] border border-[#262B38] shadow-2xl shadow-black/70 p-6 gap-4"):
            with ui.row().classes("items-center gap-2.5"):
                ui.icon("music_note", color="primary").classes("text-3xl")
                with ui.column().classes("gap-0"):
                    ui.label("ytFetch").classes("text-xl font-bold text-white leading-tight")
                    ui.label("Accesso protetto").classes("text-xs text-gray-400")

            if not users_exist and is_local:
                ui.label("Configurazione iniziale (solo localhost)").classes("text-sm font-semibold text-amber-300")
                ui.label(
                    "Crea il primo account per proteggere ytFetch. Potrai creare altri utenti solo accedendo da questo PC (localhost)."
                ).classes("text-xs text-gray-400")

                setup_user = ui.input("Nuovo username", placeholder="es. Lory").props("outlined dark").classes("w-full")
                setup_pass = ui.input("Password (min 4 caratteri)", password=True, password_toggle_button=True).props(
                    "outlined dark"
                ).classes("w-full")
                setup_err = ui.label("").classes("text-xs text-red-400")
                setup_err.set_visibility(False)

                async def _do_setup() -> None:
                    u = (setup_user.value or "").strip()
                    p = setup_pass.value or ""
                    res = await ui.run_javascript(
                        f"""
                        return await (async () => {{
                            const r = await fetch('/api/auth/users', {{
                                method: 'POST',
                                credentials: 'same-origin',
                                headers: {{'Content-Type': 'application/json'}},
                                body: JSON.stringify({{username: {json.dumps(u)}, password: {json.dumps(p)}, auto_login: true}})
                            }});
                            const d = await r.json().catch(() => ({{}}));
                            if (r.ok) {{ window.location.href = '/'; return null; }}
                            return d.error || 'Errore creazione utente.';
                        }})();
                        """,
                        timeout=10.0,
                    )
                    if res:
                        setup_err.set_text(str(res))
                        setup_err.set_visibility(True)

                ui.button("Crea account e accedi", icon="person_add", on_click=_do_setup).props(
                    "unelevated color=primary"
                ).classes("ytf-btn-primary w-full min-h-[44px]")
            elif not users_exist:
                with ui.row().classes("items-start gap-2 bg-amber-950/40 border border-amber-700/60 rounded p-3"):
                    ui.icon("lock", color="warning").classes("text-xl shrink-0")
                    ui.label(
                        "Nessun account configurato. Per motivi di sicurezza, il primo utente può essere creato solo dal PC locale aprendo http://127.0.0.1:5000."
                    ).classes("text-xs text-amber-200")
            else:
                login_user = ui.input("Username").props("outlined dark autocomplete=username").classes("w-full")
                login_pass = (
                    ui.input("Password", password=True, password_toggle_button=True)
                    .props("outlined dark autocomplete=current-password")
                    .classes("w-full")
                )
                login_err = ui.label("").classes("text-xs text-red-400")
                login_err.set_visibility(False)

                async def _do_login() -> None:
                    u = (login_user.value or "").strip()
                    p = login_pass.value or ""
                    res = await ui.run_javascript(
                        f"""
                        return await (async () => {{
                            const r = await fetch('/api/auth/login', {{
                                method: 'POST',
                                credentials: 'same-origin',
                                headers: {{'Content-Type': 'application/json'}},
                                body: JSON.stringify({{username: {json.dumps(u)}, password: {json.dumps(p)}}})
                            }});
                            const d = await r.json().catch(() => ({{}}));
                            if (r.ok) {{ window.location.href = '/'; return null; }}
                            return d.error || 'Credenziali non valide.';
                        }})();
                        """,
                        timeout=10.0,
                    )
                    if res:
                        login_err.set_text(str(res))
                        login_err.set_visibility(True)

                login_pass.on("keydown.enter", _do_login)
                ui.button("Accedi", icon="login", on_click=_do_login).props("unelevated color=primary").classes(
                    "ytf-btn-primary w-full min-h-[44px]"
                )


@ui.page("/")
def main_page(client: Client):
    """Render the ytFetch web interface (authenticated & confined to Music root)."""
    current_user = get_authenticated_user(client.request)
    if not current_user:
        return RedirectResponse("/login", status_code=302)

    is_local_admin = is_localhost_request(client.request)
    music_root = get_music_root()
    try:
        os.makedirs(music_root, exist_ok=True)
    except OSError:
        pass

    client_info = _extract_client_info(client.request, client_id=client.id, username=current_user)
    _log_event("CONNECT", client_info, "Sessione UI aperta")
    ui.colors(**YTFETCH_UI_COLORS)
    ui.dark_mode(True)
    ui.add_head_html(YTFETCH_HEAD_HTML)
    ui.query("body").classes("bg-[#050507] text-gray-100 overflow-x-hidden")

    current_settings = load_settings()
    current_settings.download_dir = clamp_to_music_root(current_settings.download_dir, music_root)
    current_settings.recent_dirs = [
        d for d in current_settings.recent_dirs if is_path_within_root(d, music_root)
    ] or [current_settings.download_dir]
    state: dict[str, Any] = current_settings.to_dict()
    lan_ip = get_lan_ip()

    progress_lock = threading.Lock()
    cancel_event = threading.Event()
    progress_state: dict[str, Any] = {
        "active": False,
        "phase": "idle",
        "percent": 0.0,
        "percent_str": "0%",
        "speed_str": "--",
        "eta_str": "--",
        "current_title": "",
        "track_index": 1,
        "track_total": 1,
        "postprocessor_name": "",
    }
    runtime_state: dict[str, Any] = {
        "downloading": False,
        "last_saved_dir": state["download_dir"],
        "last_download_token": None,
        "last_download_filename": None,
    }

    # References populated during UI construction
    ui_refs: dict[str, Any] = {}

    def _current_settings_obj() -> DownloadSettings:
        return DownloadSettings.from_dict(state)

    def _persist_state(*, add_recent: bool = False) -> None:
        settings_obj = _current_settings_obj()
        if add_recent:
            settings_obj.add_recent_dir(settings_obj.download_dir)
            state["recent_dirs"] = list(settings_obj.recent_dirs)
        state["download_dir"] = settings_obj.download_dir
        save_settings(settings_obj)
        _refresh_dynamic_summaries()

    def _refresh_dynamic_summaries() -> None:
        fmt = str(state.get("audio_format", "mp3"))
        qual = str(state.get("audio_quality", "192"))
        fmt_label = AUDIO_FORMATS.get(fmt, fmt.upper())
        if fmt in LOSSLESS_FORMATS:
            summary = f"{fmt_label} · Lossless"
        else:
            q_label = "Best" if qual == "0" else f"{qual} kbps"
            summary = f"{fmt_label} · {q_label}"

        if "summary_badge" in ui_refs:
            ui_refs["summary_badge"].set_text(summary)

        delivery_mode = "local" if is_local_admin else str(state.get("delivery_mode", "local"))
        if delivery_mode not in DELIVERY_MODES:
            delivery_mode = "local"
        uses_pc = delivery_mode in ("local", "both")

        folder = str(state.get("download_dir", ""))
        folder_short = os.path.basename(os.path.normpath(folder)) or folder
        if "header_folder_btn" in ui_refs:
            ui_refs["header_folder_btn"].set_text(folder_short)
            ui_refs["header_folder_btn"].tooltip(folder)
            ui_refs["header_folder_btn"].set_visibility(uses_pc)

        if "folder_card" in ui_refs:
            ui_refs["folder_card"].set_visibility(uses_pc)
        if "client_only_card" in ui_refs:
            ui_refs["client_only_card"].set_visibility(not uses_pc)

        if "delivery_toggle" in ui_refs and ui_refs["delivery_toggle"].value != delivery_mode:
            ui_refs["delivery_toggle"].value = delivery_mode

        if "quality_select" in ui_refs:
            is_lossless = fmt in LOSSLESS_FORMATS
            ui_refs["quality_select"].set_enabled(not is_lossless)
            if "lossless_hint" in ui_refs:
                ui_refs["lossless_hint"].set_visibility(is_lossless)

        if "thumb_crop_switch" in ui_refs:
            thumb_supported = fmt in THUMBNAIL_SUPPORTED_FORMATS
            embed_thumb = bool(state.get("embed_thumbnail", True))
            ui_refs["thumb_switch"].set_enabled(thumb_supported)
            ui_refs["thumb_crop_switch"].set_enabled(thumb_supported and embed_thumb)
            if "wav_thumb_hint" in ui_refs:
                ui_refs["wav_thumb_hint"].set_visibility(not thumb_supported)

        playlist_on = bool(state.get("download_playlist", False))
        if "playlist_subfolder_switch" in ui_refs:
            ui_refs["playlist_subfolder_switch"].set_enabled(playlist_on)
        if "playlist_max_input" in ui_refs:
            ui_refs["playlist_max_input"].set_enabled(playlist_on)

        if "quick_mode_toggle" in ui_refs:
            expected_mode = "playlist" if playlist_on else "single"
            if ui_refs["quick_mode_toggle"].value != expected_mode:
                ui_refs["quick_mode_toggle"].value = expected_mode

        if "recent_dirs_row" in ui_refs:
            _render_recent_dirs()

    def _apply_folder(selected_path: str) -> None:
        safe_path, err = resolve_safe_music_path(selected_path, music_root)
        if err or not safe_path:
            ui.notify(err or "Accesso consentito solo alla cartella Musica.", type="warning")
            if "folder_input" in ui_refs:
                ui_refs["folder_input"].value = state["download_dir"]
            return
        state["download_dir"] = safe_path
        if "folder_input" in ui_refs:
            ui_refs["folder_input"].value = state["download_dir"]
        _persist_state(add_recent=True)
        ui.notify(f"Cartella impostata: {state['download_dir']}", type="positive")

    def _open_folder_picker() -> None:
        picker = FolderPickerDialog(
            initial_path=str(state.get("download_dir", "")),
            recent_dirs=list(state.get("recent_dirs", [])),
            on_select=_apply_folder,
            root_dir=music_root,
        )
        picker.open()

    async def _open_native_folder_picker() -> None:
        selected, err = await asyncio.to_thread(_pick_folder_native_windows, str(state.get("download_dir", "")))
        if selected:
            _apply_folder(selected)
        elif err:
            ui.notify(err, type="warning")
            _open_folder_picker()

    def _render_recent_dirs() -> None:
        row = ui_refs.get("recent_dirs_row")
        if row is None:
            return
        row.clear()
        recent = list(state.get("recent_dirs", []))
        current_key = os.path.normcase(os.path.normpath(str(state.get("download_dir", ""))))
        with row:
            ui.label("Cartelle recenti:").classes("text-xs text-gray-400")
            for path in recent:
                norm = os.path.normpath(path)
                label = os.path.basename(norm) or norm
                is_active = os.path.normcase(norm) == current_key
                btn = ui.button(
                    label,
                    icon="folder" if is_active else "history",
                    on_click=lambda p=norm: _apply_folder(p),
                ).props("unelevated dense no-caps size=sm").classes(
                    f"text-xs px-2.5 {'ytf-btn-primary' if is_active else 'ytf-chip'}"
                )
                btn.tooltip(norm)

    def _render_history() -> None:
        container = ui_refs.get("history_container")
        if container is None:
            return
        container.clear()
        with HISTORY_LOCK:
            history_snapshot = list(DOWNLOAD_HISTORY)
        with CLIENT_FILES_LOCK:
            active_tokens = set(PENDING_CLIENT_FILES.keys())

        with container:
            if not history_snapshot:
                with ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-8 items-center text-center"):
                    ui.icon("history", color="grey").classes("text-4xl mb-2")
                    ui.label("Nessun download registrato.").classes("text-gray-400 text-sm")
                return

            for item in history_snapshot:
                status = item["status"]
                if status == "success":
                    icon_name, icon_color = "check_circle", "positive"
                elif status == "cancelled":
                    icon_name, icon_color = "cancel", "warning"
                else:
                    icon_name, icon_color = "error", "negative"

                with ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-3.5"):
                    with ui.row().classes("w-full items-center justify-between gap-3 no-wrap"):
                        with ui.row().classes("items-center gap-3 min-w-0 flex-1"):
                            ui.icon(icon_name, color=icon_color).classes("text-2xl shrink-0")
                            with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                ui.label(item["title"]).classes("font-medium text-sm text-white truncate w-full")
                                subtitle_parts = [item["timestamp"], item["format"]]
                                if item.get("is_playlist"):
                                    subtitle_parts.append(f"Playlist ({item.get('total_count', 0)} brani)")
                                subtitle_parts.append(item["download_dir"])
                                ui.label(" · ".join(subtitle_parts)).classes("text-xs text-gray-400 truncate w-full")
                                if item.get("error"):
                                    ui.label(item["error"]).classes("text-xs text-red-400 truncate w-full")

                        with ui.row().classes("items-center gap-1.5 shrink-0"):
                            tok = item.get("download_token")
                            fname = item.get("download_filename")
                            if tok and tok in active_tokens:
                                ui.button(
                                    icon="download",
                                    on_click=lambda t=tok, f=fname: ui.download(f"/api/file/{t}", filename=f),
                                ).props("unelevated round size=sm").classes("ytf-btn-primary").tooltip("Scarica sul dispositivo")
                            if item.get("delivery_mode", "local") != "client":
                                ui.button(
                                    icon="folder_open",
                                    on_click=lambda p=item["download_dir"]: _notify_open_folder(p),
                                ).props("unelevated round size=sm").classes("ytf-btn-icon").tooltip("Apri cartella")

    def _notify_open_folder(path: str) -> None:
        ok, msg = _open_folder_in_explorer(path)
        ui.notify(msg, type="info" if ok else "warning")

    # -----------------------------------------------------------------------
    # LAN Info Dialog
    # -----------------------------------------------------------------------
    with ui.dialog() as lan_dialog, ui.card().classes("bg-[#0E1015] border border-[#2C3344] shadow-2xl shadow-black/80 p-5 max-w-md w-full gap-3"):
        with ui.row().classes("w-full items-center justify-between"):
            with ui.row().classes("items-center gap-2"):
                ui.icon("wifi", color="primary").classes("text-2xl")
                ui.label("Accesso da Rete Locale & API").classes("text-lg font-semibold text-white")
            ui.button(icon="close", on_click=lan_dialog.close).props("flat round dense color=grey")

        ui.label("Puoi aprire ytFetch anche dal telefono o da altri dispositivi sulla stessa Wi-Fi:").classes("text-sm text-gray-300")
        ui.code(f"http://{lan_ip}:5000").classes("w-full text-sm")
        ui.label("Endpoint API per automazioni / scorciatoie iOS & Android:").classes("text-xs text-gray-400 mt-1")
        ui.code(f"http://{lan_ip}:5000/download?url=URL_YOUTUBE").classes("w-full text-xs")
        with ui.row().classes("w-full justify-end"):
            ui.button("Chiudi", on_click=lan_dialog.close).props("unelevated no-caps color=primary").classes("ytf-btn-primary px-4")

    # -----------------------------------------------------------------------
    # Header
    # -----------------------------------------------------------------------
    with ui.header().classes("bg-[#08090C] border-b border-[#232734] px-3 sm:px-4 py-2 sm:py-2.5"):
        with ui.row().classes("w-full max-w-5xl mx-auto items-center justify-between gap-2 no-wrap"):
            with ui.row().classes("items-center gap-2 min-w-0"):
                ui.icon("music_note", color="primary").classes("text-2xl sm:text-3xl shrink-0")
                with ui.column().classes("gap-0 min-w-0"):
                    ui.label("ytFetch").classes("text-base sm:text-lg font-bold tracking-tight text-white leading-tight")
                    ui.label("YouTube Audio Downloader").classes("ytf-desktop-block text-[11px] text-gray-400 leading-tight")

            with ui.row().classes("items-center gap-1.5 sm:gap-2 shrink-0"):
                ui_refs["header_folder_btn"] = ui.button(
                    os.path.basename(os.path.normpath(state["download_dir"])) or state["download_dir"],
                    icon="folder",
                    on_click=_open_folder_picker,
                ).props("unelevated dense no-caps size=sm").classes("ytf-btn-action max-w-[130px] sm:max-w-[220px] truncate px-2.5")

                ui.button(icon="wifi", on_click=lan_dialog.open).props("unelevated round size=sm").classes("ytf-btn-icon").tooltip(
                    f"Accesso rete: http://{lan_ip}:5000"
                )

                ui.badge(current_user, color="secondary").classes("ytf-desktop-inline text-xs px-2.5 py-1 border border-[#353D50]")

                async def _do_logout() -> None:
                    await ui.run_javascript(
                        "await fetch('/api/auth/logout', {method:'POST', credentials:'same-origin'}); window.location.href='/login';",
                        timeout=5.0,
                    )

                ui.button(icon="logout", on_click=_do_logout).props("unelevated round size=sm").classes("ytf-btn-icon").tooltip(
                    f"Esci ({current_user})"
                )

    # -----------------------------------------------------------------------
    # Main Content Container + Responsive Tabs (Top Desktop / Bottom Mobile)
    # -----------------------------------------------------------------------
    nav_state = {"tab": "download"}
    tab_callbacks: dict[str, Any] = {}

    def _on_tab_changed(tab_name: Any) -> None:
        if tab_name == "player":
            cb = tab_callbacks.get("on_player_enter")
            if callable(cb):
                cb()

    with ui.column().classes("w-full max-w-5xl mx-auto px-3 sm:px-4 pt-4 pb-24 sm:pb-6 gap-4"):
        with (
            ui.tabs(on_change=lambda e: _on_tab_changed(e.value))
            .props("align=justify indicator-color=primary active-color=primary")
            .classes("ytf-desktop-flex ytf-tabs w-full bg-[#0E1015] rounded-lg border border-[#262B38] p-1 shadow-lg shadow-black/60") as desktop_tabs
        ):
            ui.tab("download", label="Download", icon="download")
            ui.tab("player", label="Player", icon="play_circle")
            ui.tab("settings", label="Impostazioni Avanzate", icon="tune")
            ui.tab("history", label="Cronologia", icon="history")
        desktop_tabs.bind_value(nav_state, "tab")

        with ui.tab_panels(value="download", on_change=lambda e: _on_tab_changed(e.value)).classes("w-full bg-transparent p-0") as panels:
            panels.bind_value(nav_state, "tab")
            # ===============================================================
            # TAB 1: DOWNLOAD
            # ===============================================================
            with ui.tab_panel("download").classes("p-0 gap-3 sm:gap-4 flex flex-col"):
                # 1. URL Input Card
                with ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-4 sm:p-5 gap-3"):
                    ui.label("Link YouTube o YouTube Music").classes("text-sm font-semibold text-gray-200")
                    with ui.element("div").classes("w-full flex flex-col sm:flex-row items-stretch sm:items-center gap-2"):
                        url_input = (
                            ui.input(placeholder="Incolla qui l'URL del brano, playlist o mix...")
                            .props("outlined dark clearable")
                            .classes("w-full sm:flex-1")
                        )

                        async def _paste_from_clipboard() -> None:
                            try:
                                text = await ui.clipboard.read()
                            except Exception:
                                text = ""
                            cleaned = (text or "").strip()
                            if cleaned:
                                url_input.value = cleaned
                                ui.notify("Link incollato dagli appunti.", type="info")
                            else:
                                ui.notify("Tieni premuto nel campo URL e seleziona 'Incolla'.", type="warning")

                        with ui.element("div").classes("w-full sm:w-auto flex flex-row items-center gap-2 shrink-0"):
                            ui.button(
                                icon="content_paste",
                                on_click=_paste_from_clipboard,
                            ).props("unelevated no-caps").classes("ytf-btn-action min-h-[44px] px-3").tooltip("Incolla dagli appunti")
                            preview_btn = (
                                ui.button("Anteprima", icon="search")
                                .props("unelevated no-caps")
                                .classes("ytf-btn-action flex-1 sm:flex-initial min-h-[44px] px-4")
                            )
                            download_btn = (
                                ui.button("Scarica Audio", icon="download")
                                .props("unelevated no-caps color=primary")
                                .classes("ytf-btn-primary flex-1 sm:flex-initial min-h-[44px] px-5")
                            )

                    # Quick controls bar
                    with ui.element("div").classes(
                        "w-full flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2.5 pt-3 border-t border-[#232734]"
                    ):
                        def _on_quick_mode_change(e: Any) -> None:
                            is_pl = e.value == "playlist"
                            if bool(state.get("download_playlist")) != is_pl:
                                state["download_playlist"] = is_pl
                                _persist_state()

                        ui_refs["quick_mode_toggle"] = (
                            ui.toggle(
                                {"single": "Singolo", "playlist": "Playlist / Mix"},
                                value="playlist" if state["download_playlist"] else "single",
                                on_change=_on_quick_mode_change,
                            )
                            .props("dense no-caps unelevated toggle-color=primary")
                            .classes("ytf-segmented w-full sm:w-auto")
                        )

                        with ui.row().classes("w-full sm:w-auto items-center justify-between sm:justify-end gap-3 flex-wrap"):
                            with ui.row().classes("items-center gap-3"):
                                ui.switch("Metadati").bind_value(state, "embed_metadata").on(
                                    "update:model-value", lambda _: _persist_state()
                                ).props("dense color=primary")

                                ui.switch("Copertina").bind_value(state, "embed_thumbnail").on(
                                    "update:model-value", lambda _: _persist_state()
                                ).props("dense color=primary")

                            with ui.row().classes("items-center gap-2"):
                                ui_refs["summary_badge"] = ui.badge("MP3 · 192 kbps", color="secondary").classes(
                                    "text-xs px-2.5 py-1 border border-[#353D50]"
                                )
                                ui.button(
                                    "Impostazioni",
                                    icon="tune",
                                    on_click=lambda: nav_state.update({"tab": "settings"}),
                                ).props("unelevated dense no-caps size=sm").classes("ytf-btn-action px-3")

                    # Runtime delivery mode selector
                    with ui.element("div").classes(
                        "w-full flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2 pt-3 border-t border-[#232734]"
                    ):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("devices", color="primary").classes("text-lg")
                            ui.label("Destinazione file:").classes("text-xs font-medium text-gray-300")

                        if is_local_admin:
                            with ui.element("div").classes(
                                "inline-flex items-center bg-[#06070A] border border-[#2C3344] rounded-[10px] p-1 w-fit"
                            ):
                                with ui.row().classes(
                                    "items-center gap-1.5 bg-[#FF4757] text-white border border-[#FF7B89] rounded-[7px] px-3.5 py-1.5 text-xs font-semibold shadow-[0_0_12px_rgba(255,71,87,0.42)] whitespace-nowrap"
                                ):
                                    ui.icon("computer").classes("text-sm")
                                    ui.label("Su questo PC").classes("text-xs font-semibold text-white whitespace-nowrap")
                        else:
                            def _on_delivery_mode_change(e: Any) -> None:
                                new_mode = str(e.value or "local")
                                if new_mode in DELIVERY_MODES and state.get("delivery_mode") != new_mode:
                                    state["delivery_mode"] = new_mode
                                    _persist_state()

                            ui_refs["delivery_toggle"] = (
                                ui.toggle(
                                    {
                                        "local": "Su PC",
                                        "client": "Questo device",
                                        "both": "Entrambi",
                                    },
                                    value=state.get("delivery_mode", "local"),
                                    on_change=_on_delivery_mode_change,
                                )
                                .props("dense no-caps unelevated toggle-color=primary")
                                .classes("ytf-segmented w-full sm:w-auto")
                            )

                # 2. Destination Folder Card (visible for local / both)
                folder_card = ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-4 gap-3")
                ui_refs["folder_card"] = folder_card
                with folder_card:
                    with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("folder_open", color="amber").classes("text-xl")
                            ui.label("Cartella di destinazione").classes("text-sm font-semibold text-gray-200")
                        with ui.row().classes("items-center gap-2"):
                            if os.name == "nt":
                                ui.button(
                                    "Finestra Windows",
                                    icon="desktop_windows",
                                    on_click=_open_native_folder_picker,
                                ).props("unelevated dense no-caps size=sm").classes("ytf-desktop-inline ytf-btn-amber min-h-[36px] px-3").tooltip(
                                    "Apri selettore cartelle nativo di Windows"
                                )
                            ui.button("Sfoglia...", icon="drive_folder_upload", on_click=_open_folder_picker).props(
                                "unelevated dense no-caps size=sm"
                            ).classes("ytf-btn-action min-h-[36px] px-3")

                    with ui.element("div").classes("w-full flex flex-col sm:flex-row items-stretch sm:items-center gap-2"):
                        folder_input = (
                            ui.input(value=state["download_dir"], placeholder="Percorso cartella di download...")
                            .props("outlined dense dark")
                            .classes("w-full sm:flex-1 text-sm")
                        )
                        ui_refs["folder_input"] = folder_input
                        folder_input.on("keydown.enter", lambda: _apply_folder(folder_input.value))
                        folder_input.on("blur", lambda: _apply_folder(folder_input.value) if folder_input.value != state["download_dir"] else None)

                        with ui.row().classes("w-full sm:w-auto items-center justify-end gap-2"):
                            ui.button(
                                "Copia",
                                icon="content_copy",
                                on_click=lambda: (
                                    ui.clipboard.write(state["download_dir"]),
                                    ui.notify("Percorso copiato negli appunti", type="info"),
                                ),
                            ).props("unelevated dense no-caps").classes("ytf-btn-action flex-1 sm:flex-initial min-h-[40px] px-3").tooltip(
                                "Copia percorso"
                            )

                            ui.button(
                                "Apri",
                                icon="open_in_new",
                                on_click=lambda: _notify_open_folder(state["download_dir"]),
                            ).props("unelevated dense no-caps").classes("ytf-btn-action flex-1 sm:flex-initial min-h-[40px] px-3").tooltip(
                                "Apri in Esplora File"
                            )

                    ui_refs["recent_dirs_row"] = ui.row().classes("w-full flex-wrap items-center gap-1.5")

                client_only_card = ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-4")
                ui_refs["client_only_card"] = client_only_card
                client_only_card.set_visibility(False)
                with client_only_card:
                    with ui.row().classes("w-full items-center gap-3 no-wrap"):
                        ui.icon("cloud_download", color="primary").classes("text-2xl shrink-0")
                        with ui.column().classes("gap-0.5 min-w-0"):
                            ui.label("Invio diretto al dispositivo attivo").classes("text-sm font-semibold text-white")
                            ui.label(
                                "Il brano (o l'archivio ZIP per le playlist) verrà scaricato direttamente dal browser senza salvarlo nella cartella Musica del PC."
                            ).classes("text-xs text-gray-400")

                # 3. Preview Card (hidden until fetched)
                preview_card = ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-4 gap-3")
                preview_card.set_visibility(False)
                with preview_card:
                    with ui.element("div").classes("w-full flex flex-col sm:flex-row items-start gap-3 sm:gap-4"):
                        preview_thumb = ui.image().classes("w-full sm:w-44 h-44 sm:h-28 object-cover rounded-lg bg-[#07080B]")
                        with ui.column().classes("w-full sm:flex-1 gap-1.5 min-w-0"):
                            preview_title = ui.label("").classes("text-base font-semibold text-white leading-snug break-words")
                            preview_meta = ui.label("").classes("text-xs text-gray-400")
                            with ui.row().classes("items-center gap-2 flex-wrap"):
                                preview_type_badge = ui.badge("", color="primary").classes("text-xs")
                                preview_count_badge = ui.badge("", color="secondary").classes("text-xs border border-[#353D50]")

                    playlist_hint_banner = ui.element("div").classes(
                        "w-full flex flex-col sm:flex-row items-start sm:items-center justify-between gap-2 bg-amber-950/40 border border-amber-700/60 rounded px-3 py-2"
                    )
                    playlist_hint_banner.set_visibility(False)
                    with playlist_hint_banner:
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("playlist_play", color="warning").classes("text-xl shrink-0")
                            ui.label(
                                "Questo link contiene una Playlist/Mix, ma al momento sei in modalità 'Brano singolo'."
                            ).classes("text-xs text-amber-200")

                        def _switch_to_playlist_and_preview() -> None:
                            state["download_playlist"] = True
                            _persist_state()
                            asyncio.create_task(run_preview())

                        ui.button("Passa a Playlist", on_click=_switch_to_playlist_and_preview).props(
                            "unelevated dense no-caps size=sm color=warning text-color=black"
                        ).classes("w-full sm:w-auto min-h-[36px] font-semibold")

                    playlist_entries_exp = ui.expansion("Brani rilevati nella playlist", icon="queue_music").classes(
                        "w-full bg-[#07080B] rounded border border-[#232734] text-sm"
                    )
                    playlist_entries_exp.set_visibility(False)
                    with playlist_entries_exp:
                        playlist_entries_col = ui.column().classes("w-full gap-1 p-2 max-h-56 overflow-y-auto")

                # 4. Live Progress & Result Card
                progress_card = ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-4 gap-3")
                progress_card.set_visibility(False)
                with progress_card:
                    with ui.row().classes("w-full items-center justify-between gap-2"):
                        with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                            progress_status_lbl = ui.label("In attesa...").classes("text-xs uppercase tracking-wider text-primary font-semibold")
                            progress_title_lbl = ui.label("").classes("text-sm font-medium text-white truncate w-full")
                        cancel_btn = ui.button("Annulla", icon="stop").props("unelevated dense no-caps").classes("ytf-btn-danger min-h-[36px] px-3")

                    progress_bar = ui.linear_progress(value=0.0, size="10px", show_value=False, color="primary").props("rounded")
                    with ui.row().classes("w-full items-center justify-between gap-2 text-xs text-gray-400 flex-wrap"):
                        progress_track_lbl = ui.label("")
                        progress_stats_lbl = ui.label("")

                result_banner = ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-4 gap-2")
                result_banner.set_visibility(False)
                with result_banner:
                    with ui.element("div").classes("w-full flex flex-col sm:flex-row items-stretch sm:items-center justify-between gap-3"):
                        with ui.row().classes("items-center gap-2.5 min-w-0 flex-1"):
                            result_icon = ui.icon("check_circle", color="positive").classes("text-2xl shrink-0")
                            with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                result_heading = ui.label("").classes("text-sm font-semibold text-white break-words")
                                result_detail = ui.label("").classes("text-xs text-gray-400 break-all")
                        with ui.element("div").classes("w-full sm:w-auto flex flex-col sm:flex-row items-stretch sm:items-center gap-2"):
                            result_download_btn = (
                                ui.button(
                                    "Scarica sul dispositivo",
                                    icon="download",
                                    on_click=lambda: (
                                        ui.download(
                                            f"/api/file/{runtime_state['last_download_token']}",
                                            filename=runtime_state.get("last_download_filename"),
                                        )
                                        if runtime_state.get("last_download_token")
                                        else None
                                    ),
                                )
                                .props("unelevated dense no-caps color=primary")
                                .classes("ytf-btn-primary w-full sm:w-auto min-h-[42px] px-4")
                            )
                            result_download_btn.set_visibility(False)
                            result_open_btn = (
                                ui.button(
                                    "Apri cartella",
                                    icon="folder_open",
                                    on_click=lambda: _notify_open_folder(runtime_state.get("last_saved_dir") or state["download_dir"]),
                                )
                                .props("unelevated dense no-caps color=positive text-color=black")
                                .classes("w-full sm:w-auto min-h-[42px] px-4 font-semibold")
                            )

            # ===============================================================
            # TAB 2: IMPOSTAZIONI AVANZATE
            # ===============================================================
            with ui.tab_panel("settings").classes("p-0 gap-4 flex flex-col"):
                with ui.element("div").classes("w-full grid grid-cols-1 md:grid-cols-2 gap-3 sm:gap-4"):
                    # Card A: Audio & Formato
                    with ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-5 gap-3"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("graphic_eq", color="primary").classes("text-xl")
                            ui.label("Audio & Formato").classes("text-base font-semibold text-white")

                        ui.select(
                            AUDIO_FORMATS,
                            label="Formato audio di output",
                        ).bind_value(state, "audio_format").on(
                            "update:model-value", lambda _: _persist_state()
                        ).props("outlined dense dark").classes("w-full")

                        ui_refs["quality_select"] = (
                            ui.select(
                                AUDIO_QUALITIES,
                                label="Qualità / Bitrate",
                            )
                            .bind_value(state, "audio_quality")
                            .on("update:model-value", lambda _: _persist_state())
                            .props("outlined dense dark")
                            .classes("w-full")
                        )

                        ui_refs["lossless_hint"] = ui.label(
                            "I formati lossless (FLAC/WAV) mantengono la massima qualità senza bitrate fisso."
                        ).classes("text-xs text-amber-400")

                        if is_local_admin:
                            ui.select(
                                {"local": "Su questo PC"},
                                value="local",
                                label="Modalità consegna file",
                            ).props("outlined dense dark disable").classes("w-full")
                            ui.label("Da localhost i file vengono sempre salvati su questo PC.").classes("text-xs text-gray-400")
                        else:
                            ui.select(
                                DELIVERY_MODES,
                                label="Modalità consegna file",
                            ).bind_value(state, "delivery_mode").on(
                                "update:model-value", lambda _: _persist_state()
                            ).props("outlined dense dark").classes("w-full")

                    # Card B: Playlist & Mix
                    with ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-5 gap-3"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("playlist_play", color="primary").classes("text-xl")
                            ui.label("Playlist & Mix").classes("text-base font-semibold text-white")

                        ui.switch("Scarica intera Playlist / Mix (invece del singolo brano)").bind_value(
                            state, "download_playlist"
                        ).on("update:model-value", lambda _: _persist_state()).props("color=primary")

                        ui_refs["playlist_subfolder_switch"] = (
                            ui.switch("Crea una sottocartella con il nome della playlist")
                            .bind_value(state, "playlist_subfolder")
                            .on("update:model-value", lambda _: _persist_state())
                            .props("color=primary")
                        )

                        ui_refs["playlist_max_input"] = (
                            ui.number(
                                label="Limite massimo brani (0 = illimitato)",
                                min=0,
                                max=500,
                                step=1,
                            )
                            .bind_value(state, "playlist_max_items")
                            .on("update:model-value", lambda _: _persist_state())
                            .props("outlined dense dark")
                            .classes("w-full")
                        )

                    # Card C: Metadati & Copertina
                    with ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-5 gap-3"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("album", color="primary").classes("text-xl")
                            ui.label("Metadati & Copertina").classes("text-base font-semibold text-white")

                        ui.switch("Incorpora metadati (Titolo, Artista, Tag)").bind_value(
                            state, "embed_metadata"
                        ).on("update:model-value", lambda _: _persist_state()).props("color=primary")

                        ui_refs["thumb_switch"] = (
                            ui.switch("Incorpora copertina album (Thumbnail)")
                            .bind_value(state, "embed_thumbnail")
                            .on("update:model-value", lambda _: _persist_state())
                            .props("color=primary")
                        )

                        ui_refs["thumb_crop_switch"] = (
                            ui.switch("Ritaglia copertina in formato quadrato 1:1")
                            .bind_value(state, "crop_thumbnail_square")
                            .on("update:model-value", lambda _: _persist_state())
                            .props("color=primary")
                        )

                        ui_refs["wav_thumb_hint"] = ui.label(
                            "Il formato WAV non supporta l'incorporamento della copertina."
                        ).classes("text-xs text-amber-400")

                    # Card D: File & Rete (yt-dlp)
                    with ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-5 gap-3"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("settings_ethernet", color="primary").classes("text-xl")
                            ui.label("File & Rete (yt-dlp)").classes("text-base font-semibold text-white")

                        def _apply_preset_template(e: Any) -> None:
                            if e.value and e.value != state.get("filename_template"):
                                state["filename_template"] = e.value
                                _persist_state()

                        ui.select(
                            FILENAME_TEMPLATES,
                            label="Preset nome file",
                            value=state["filename_template"] if state["filename_template"] in FILENAME_TEMPLATES else None,
                            on_change=_apply_preset_template,
                        ).props("outlined dense dark clearable").classes("w-full")

                        ui.input(
                            label="Template nome file yt-dlp",
                            placeholder="%(title)s",
                        ).bind_value(state, "filename_template").on(
                            "blur", lambda _: _persist_state()
                        ).props("outlined dense dark").classes("w-full text-sm")

                        ui.switch("Salta file già esistenti nella cartella").bind_value(
                            state, "skip_existing"
                        ).on("update:model-value", lambda _: _persist_state()).props("color=primary")

                        ui.switch("Nomi file sicuri (solo caratteri ASCII)").bind_value(
                            state, "restrict_filenames"
                        ).on("update:model-value", lambda _: _persist_state()).props("color=primary")

                        with ui.row().classes("w-full items-center justify-between gap-2"):
                            ui.switch("Usa cookies.txt (per brani/playlist protetti)").bind_value(
                                state, "use_cookies"
                            ).on("update:model-value", lambda _: _persist_state()).props("color=primary")
                            has_cookies = cookies_file_exists()
                            ui.badge(
                                "cookies.txt trovato" if has_cookies else "cookies.txt assente",
                                color="positive" if has_cookies else "grey-7",
                            ).classes("text-xs")

                        ui.select(
                            PLAYER_CLIENTS,
                            label="YouTube Player Client",
                        ).bind_value(state, "player_client").on(
                            "update:model-value", lambda _: _persist_state()
                        ).props("outlined dense dark").classes("w-full")

                        with ui.element("div").classes("w-full flex flex-col sm:flex-row gap-2"):
                            ui.number(
                                label="Chunk anti-throttling (MB)",
                                min=0,
                                max=50,
                                step=1,
                            ).bind_value(state, "http_chunk_size_mb").on(
                                "update:model-value", lambda _: _persist_state()
                            ).props("outlined dense dark").classes("w-full sm:flex-1")

                            ui.number(
                                label="Tentativi (retries)",
                                min=1,
                                max=50,
                                step=1,
                            ).bind_value(state, "retries").on(
                                "update:model-value", lambda _: _persist_state()
                            ).props("outlined dense dark").classes("w-full sm:flex-1")

                # Reset / Auto-save footer
                with ui.element("div").classes(
                    "w-full flex flex-col sm:flex-row items-start sm:items-center justify-between gap-2 bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 rounded-lg px-4 py-3"
                ):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("cloud_done", color="positive").classes("text-lg shrink-0")
                        ui.label("Le modifiche vengono salvate automaticamente in config.json").classes("text-xs text-gray-400")

                    def _handle_reset() -> None:
                        defaults = reset_settings()
                        for k, v in defaults.to_dict().items():
                            state[k] = v
                        if "folder_input" in ui_refs:
                            ui_refs["folder_input"].value = state["download_dir"]
                        _refresh_dynamic_summaries()
                        ui.notify("Impostazioni ripristinate ai valori predefiniti.", type="info")

                    ui.button("Ripristina predefiniti", icon="restart_alt", on_click=_handle_reset).props(
                        "unelevated dense no-caps"
                    ).classes("ytf-btn-amber w-full sm:w-auto min-h-[38px] px-3")

                if is_local_admin:
                    with ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-5 gap-3"):
                        with ui.row().classes("items-center justify-between gap-2 flex-wrap"):
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("manage_accounts", color="primary").classes("text-xl")
                                ui.label("Gestione Utenti (solo localhost)").classes("text-base font-semibold text-white")
                            ui.badge("Accesso locale verificato", color="positive").classes("text-xs")

                        users_list_col = ui.column().classes("w-full gap-1.5")

                        def _render_users_mgmt() -> None:
                            users_list_col.clear()
                            with users_list_col:
                                all_users = list_users()
                                for u_info in all_users:
                                    uname = u_info["username"]
                                    is_self = uname.casefold() == current_user.casefold()
                                    with ui.row().classes(
                                        "w-full items-center justify-between gap-2 px-3 py-2 rounded bg-[#07080B] border border-[#232734]"
                                    ):
                                        with ui.row().classes("items-center gap-2 min-w-0"):
                                            ui.icon("person", color="primary" if is_self else "grey").classes("text-lg")
                                            ui.label(uname + (" (tu)" if is_self else "")).classes("text-sm text-white")
                                            if u_info.get("created_at"):
                                                ui.label(u_info["created_at"]).classes("text-xs text-gray-500")
                                        if not is_self and len(all_users) > 1:
                                            ui.button(
                                                icon="delete",
                                                on_click=lambda target=uname: _delete_user_action(target),
                                            ).props("flat round dense color=negative").tooltip(f"Elimina {uname}")

                        def _delete_user_action(target_user: str) -> None:
                            if target_user.casefold() == current_user.casefold():
                                ui.notify("Non puoi eliminare il tuo account attivo.", type="warning")
                                return
                            ok, msg = delete_user(target_user)
                            ui.notify(msg, type="positive" if ok else "negative")
                            if ok:
                                _log_event("USER-DEL", client_info, f"Eliminato utente '{target_user}'")
                                _render_users_mgmt()

                        with ui.element("div").classes("w-full flex flex-col sm:flex-row items-stretch sm:items-center gap-2 pt-2 border-t border-[#232734]"):
                            new_uname_input = ui.input("Nuovo username").props("outlined dense dark").classes("w-full sm:flex-1")
                            new_pass_input = ui.input("Password", password=True, password_toggle_button=True).props(
                                "outlined dense dark"
                            ).classes("w-full sm:flex-1")

                            def _create_user_action() -> None:
                                u_val = (new_uname_input.value or "").strip()
                                p_val = new_pass_input.value or ""
                                ok, msg = create_user(u_val, p_val)
                                ui.notify(msg, type="positive" if ok else "negative")
                                if ok:
                                    _log_event("USER-ADD", client_info, f"Creato utente '{u_val}'")
                                    new_uname_input.value = ""
                                    new_pass_input.value = ""
                                    _render_users_mgmt()

                            ui.button("Crea utente", icon="person_add", on_click=_create_user_action).props(
                                "unelevated dense no-caps color=primary"
                            ).classes("ytf-btn-primary min-h-[40px] px-4")

                        _render_users_mgmt()

            # ===============================================================
            # TAB 3: CRONOLOGIA
            # ===============================================================
            with ui.tab_panel("history").classes("p-0 gap-3 flex flex-col"):
                with ui.row().classes("w-full items-center justify-between gap-2"):
                    ui.label("Cronologia download").classes("text-sm font-semibold text-gray-300")

                    def _clear_history() -> None:
                        with HISTORY_LOCK:
                            DOWNLOAD_HISTORY.clear()
                            clear_history()
                        _render_history()
                        ui.notify("Cronologia svuotata.", type="info")

                    ui.button("Svuota cronologia", icon="delete_sweep", on_click=_clear_history).props(
                        "unelevated dense no-caps size=sm"
                    ).classes("ytf-btn-action min-h-[36px] px-3")

                ui_refs["history_container"] = ui.column().classes("w-full gap-2")

            # ===============================================================
            # TAB 4: PLAYER (Lightweight Audio Player)
            # ===============================================================
            with ui.tab_panel("player").classes("p-0 gap-3 sm:gap-4 flex flex-col"):
                p_pref = load_player_state(default_dir=state["download_dir"])
                p_pref["player_dir"] = clamp_to_music_root(p_pref["player_dir"], music_root)
                p_pref["player_recent_dirs"] = [
                    d for d in p_pref.get("player_recent_dirs", []) if is_path_within_root(d, music_root)
                ] or [p_pref["player_dir"]]
                favorites_set: set[str] = set(p_pref.get("favorites") or [])
                player_runtime: dict[str, Any] = {
                    "tracks": [],
                    "filtered": [],
                    "queue": [],
                    "queue_pos": -1,
                    "current": None,
                    "is_playing": False,
                    "shuffle": False,
                    "repeat": "off",  # off | all | one
                    "favorites_only": False,
                    "search": "",
                    "page_limit": 60,
                    "loaded_once": False,
                    "scanning": False,
                    "scan_error": None,
                }

                def _save_player_prefs() -> None:
                    p_pref["favorites"] = sorted(favorites_set)
                    save_player_state(p_pref)

                def _add_player_recent_dir(path: str) -> None:
                    norm = os.path.normpath(path)
                    key = os.path.normcase(norm)
                    existing = [d for d in p_pref.get("player_recent_dirs", []) if os.path.normcase(os.path.normpath(d)) != key]
                    p_pref["player_recent_dirs"] = [norm, *existing][:6]

                # Hidden/Embedded lightweight HTML5 audio + JS seek/timer/MediaSession bridge
                ui.add_body_html(
                    """
                    <script>
                    window.ytfPlayer = window.ytfPlayer || {
                        bound: false,
                        seeking: false,
                        fmtTime: function(sec) {
                            if (!isFinite(sec) || sec < 0) return '00:00';
                            const s = Math.floor(sec);
                            const h = Math.floor(s / 3600);
                            const m = Math.floor((s % 3600) / 60);
                            const r = s % 60;
                            const pad = (n) => (n < 10 ? '0' + n : '' + n);
                            return h > 0 ? (h + ':' + pad(m) + ':' + pad(r)) : (pad(m) + ':' + pad(r));
                        },
                        bind: function() {
                            const audio = document.getElementById('ytfetch-audio');
                            const seek = document.getElementById('ytfetch-seek');
                            const curEl = document.getElementById('ytfetch-time-cur');
                            const durEl = document.getElementById('ytfetch-time-dur');
                            if (!audio || !seek || this.bound) return;
                            this.bound = true;

                            seek.addEventListener('input', () => {
                                this.seeking = true;
                                if (isFinite(audio.duration) && audio.duration > 0 && curEl) {
                                    curEl.textContent = this.fmtTime((parseFloat(seek.value) / 1000) * audio.duration);
                                }
                            });
                            seek.addEventListener('change', () => {
                                if (isFinite(audio.duration) && audio.duration > 0) {
                                    audio.currentTime = (parseFloat(seek.value) / 1000) * audio.duration;
                                }
                                this.seeking = false;
                            });
                            audio.addEventListener('loadedmetadata', () => {
                                if (durEl) durEl.textContent = this.fmtTime(audio.duration);
                                seek.disabled = !(isFinite(audio.duration) && audio.duration > 0);
                            });
                            audio.addEventListener('timeupdate', () => {
                                if (this.seeking) return;
                                if (curEl) curEl.textContent = this.fmtTime(audio.currentTime);
                                if (isFinite(audio.duration) && audio.duration > 0) {
                                    seek.value = Math.round((audio.currentTime / audio.duration) * 1000);
                                }
                            });
                            audio.addEventListener('play', () => {
                                emitEvent('ytfetch-play-state', {playing: true});
                            });
                            audio.addEventListener('pause', () => {
                                emitEvent('ytfetch-play-state', {playing: false});
                            });
                            audio.addEventListener('ended', () => {
                                emitEvent('ytfetch-track-ended');
                            });

                            if ('mediaSession' in navigator) {
                                try {
                                    navigator.mediaSession.setActionHandler('play', () => audio.play());
                                    navigator.mediaSession.setActionHandler('pause', () => audio.pause());
                                    navigator.mediaSession.setActionHandler('nexttrack', () => emitEvent('ytfetch-media-next'));
                                    navigator.mediaSession.setActionHandler('previoustrack', () => emitEvent('ytfetch-media-prev'));
                                    navigator.mediaSession.setActionHandler('seekbackward', () => this.seekDelta(-10));
                                    navigator.mediaSession.setActionHandler('seekforward', () => this.seekDelta(10));
                                } catch (e) {}
                            }
                        },
                        loadAndPlay: function(url, title, artist, album, artUrl) {
                            this.bind();
                            const audio = document.getElementById('ytfetch-audio');
                            const seek = document.getElementById('ytfetch-seek');
                            const curEl = document.getElementById('ytfetch-time-cur');
                            const durEl = document.getElementById('ytfetch-time-dur');
                            if (!audio) return;
                            if (seek) { seek.value = 0; seek.disabled = true; }
                            if (curEl) curEl.textContent = '00:00';
                            if (durEl) durEl.textContent = '00:00';
                            audio.src = url;
                            audio.load();
                            audio.play().catch(() => {});
                            if ('mediaSession' in navigator && typeof MediaMetadata !== 'undefined') {
                                try {
                                    const artwork = artUrl ? [{ src: window.location.origin + artUrl }] : [];
                                    navigator.mediaSession.metadata = new MediaMetadata({
                                        title: title || 'Brano',
                                        artist: artist || '',
                                        album: album || '',
                                        artwork: artwork
                                    });
                                } catch (e) {}
                            }
                        },
                        togglePlay: function() {
                            this.bind();
                            const audio = document.getElementById('ytfetch-audio');
                            if (!audio || !audio.src) return false;
                            if (audio.paused) {
                                audio.play().catch(() => {});
                            } else {
                                audio.pause();
                            }
                            return true;
                        },
                        seekDelta: function(deltaSec) {
                            const audio = document.getElementById('ytfetch-audio');
                            if (!audio || !isFinite(audio.duration)) return;
                            audio.currentTime = Math.max(0, Math.min(audio.duration, (audio.currentTime || 0) + deltaSec));
                        },
                        setVolume: function(vol) {
                            const audio = document.getElementById('ytfetch-audio');
                            if (audio) audio.volume = Math.max(0, Math.min(1, vol));
                        }
                    };
                    </script>
                    """
                )

                # Queue Modal Dialog
                with ui.dialog() as queue_dialog, ui.card().classes(
                    "w-[95vw] sm:w-full max-w-xl max-h-[85vh] bg-[#0E1015] border border-[#2C3344] shadow-2xl shadow-black/80 p-4 gap-3"
                ):
                    with ui.row().classes("w-full items-center justify-between"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("queue_music", color="primary").classes("text-2xl")
                            ui.label("Coda di riproduzione").classes("text-base sm:text-lg font-semibold text-white")
                        with ui.row().classes("items-center gap-1"):
                            ui.button("Svuota", on_click=lambda: _clear_queue()).props("unelevated dense no-caps size=sm").classes("ytf-btn-danger px-2.5")
                            ui.button(icon="close", on_click=queue_dialog.close).props("flat round dense color=grey")

                    queue_scroll = ui.scroll_area().classes("w-full h-80 bg-[#07080B] rounded border border-[#232734] p-2")

                # 1. Player Folder Card
                with ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-4 gap-3"):
                    with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                        with ui.row().classes("items-center gap-2 min-w-0"):
                            ui.icon("library_music", color="primary").classes("text-xl shrink-0")
                            ui.label("Libreria Musicale").classes("text-sm font-semibold text-gray-200")
                        with ui.row().classes("items-center gap-2 flex-wrap"):
                            if os.name == "nt":
                                ui.button(
                                    "Finestra Windows",
                                    icon="desktop_windows",
                                    on_click=lambda: asyncio.create_task(_pick_player_folder_native()),
                                ).props("unelevated dense no-caps size=sm").classes("ytf-desktop-inline ytf-btn-amber min-h-[36px] px-3")
                            ui.button(
                                "Cambia cartella",
                                icon="drive_folder_upload",
                                on_click=lambda: _open_player_folder_picker(),
                            ).props("unelevated dense no-caps size=sm").classes("ytf-btn-action min-h-[36px] px-3")
                            ui.button(
                                icon="refresh",
                                on_click=lambda: asyncio.create_task(_scan_player_library(force=True)),
                            ).props("unelevated dense no-caps size=sm").classes("ytf-btn-action min-h-[36px] px-2.5").tooltip("Aggiorna libreria")

                    with ui.element("div").classes("w-full flex flex-col sm:flex-row sm:items-center justify-between gap-2"):
                        player_folder_lbl = ui.label(p_pref["player_dir"]).classes(
                            "text-xs text-gray-300 bg-[#07080B] border border-[#232734] rounded px-3 py-2 break-all flex-1"
                        )
                        with ui.row().classes("items-center justify-between sm:justify-end gap-3"):
                            ui.button(
                                "Cartella download",
                                icon="download_done",
                                on_click=lambda: asyncio.create_task(_set_player_folder(state["download_dir"])),
                            ).props("unelevated dense no-caps size=sm").classes("ytf-btn-action px-2.5")
                            ui.switch("Sottocartelle").bind_value(p_pref, "recursive").on(
                                "update:model-value",
                                lambda _: (_save_player_prefs(), asyncio.create_task(_scan_player_library(force=True))),
                            ).props("dense color=primary")

                    player_recent_row = ui.row().classes("w-full flex-wrap items-center gap-1.5")

                # 2. Now Playing Card
                with ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-4 gap-3"):
                    with ui.element("div").classes("w-full flex flex-col sm:flex-row items-center gap-3 sm:gap-4"):
                        with ui.element("div").classes(
                            "w-28 h-28 sm:w-24 sm:h-24 rounded-xl bg-[#07080B] border border-[#232734] flex items-center justify-center overflow-hidden shrink-0"
                        ):
                            np_art_img = ui.image().classes("w-full h-full object-cover")
                            np_art_img.set_visibility(False)
                            np_art_icon = ui.icon("music_note", color="primary").classes("text-4xl")

                        with ui.column().classes("w-full sm:flex-1 gap-1 min-w-0 items-center sm:items-start text-center sm:text-left"):
                            np_title = ui.label("Nessun brano in riproduzione").classes(
                                "text-base font-semibold text-white truncate w-full"
                            )
                            np_subtitle = ui.label("Scegli un brano dalla libreria qui sotto").classes(
                                "text-xs text-gray-400 truncate w-full"
                            )
                            with ui.row().classes("items-center gap-2 mt-1"):
                                np_fav_btn = (
                                    ui.button(icon="favorite_border", on_click=lambda: _toggle_current_favorite())
                                    .props("unelevated round size=sm")
                                    .classes("ytf-btn-icon")
                                    .tooltip("Preferito")
                                )
                                np_queue_btn = (
                                    ui.button("Coda (0)", icon="queue_music", on_click=lambda: _open_queue_dialog())
                                    .props("unelevated dense no-caps size=sm")
                                    .classes("ytf-btn-action px-3")
                                )

                    # Native HTML5 Audio + Client-side Seek Bar (zero server polling)
                    ui.html(
                        """
                        <div class="w-full flex flex-col gap-1.5">
                            <audio id="ytfetch-audio" preload="metadata" style="display:none;"></audio>
                            <input id="ytfetch-seek" type="range" min="0" max="1000" value="0" disabled
                                class="w-full accent-[#FF4757] cursor-pointer h-2 bg-[#141824] rounded-lg" />
                            <div class="w-full flex justify-between text-xs text-gray-400 font-mono">
                                <span id="ytfetch-time-cur">00:00</span>
                                <span id="ytfetch-time-dur">00:00</span>
                            </div>
                        </div>
                        """,
                        sanitize=False,
                    ).classes("w-full")

                    # Playback Controls Row (mirrors mobilePlayer)
                    with ui.row().classes("w-full items-center justify-between sm:justify-center gap-1.5 sm:gap-3 pt-1 no-wrap"):
                        np_shuffle_btn = (
                            ui.button(icon="shuffle", on_click=lambda: _toggle_shuffle())
                            .props("unelevated round size=sm")
                            .classes("ytf-btn-icon")
                            .tooltip("Casuale")
                        )
                        ui.button(
                            icon="replay_10",
                            on_click=lambda: ui.run_javascript("window.ytfPlayer && window.ytfPlayer.seekDelta(-10)"),
                        ).props("unelevated round size=sm").classes("ytf-btn-icon").tooltip("-10s")
                        ui.button(icon="skip_previous", on_click=lambda: _prev_track()).props(
                            "unelevated round size=md"
                        ).classes("ytf-btn-icon").tooltip("Precedente")
                        np_play_btn = (
                            ui.button(icon="play_arrow", on_click=lambda: _toggle_play_pause())
                            .props("round unelevated size=lg color=primary")
                            .classes("ytf-btn-primary min-w-[52px] min-h-[52px]")
                        )
                        ui.button(icon="skip_next", on_click=lambda: _next_track(auto_advance=False)).props(
                            "unelevated round size=md"
                        ).classes("ytf-btn-icon").tooltip("Successivo")
                        ui.button(
                            icon="forward_10",
                            on_click=lambda: ui.run_javascript("window.ytfPlayer && window.ytfPlayer.seekDelta(10)"),
                        ).props("unelevated round size=sm").classes("ytf-btn-icon").tooltip("+10s")
                        np_repeat_btn = (
                            ui.button(icon="repeat", on_click=lambda: _cycle_repeat())
                            .props("unelevated round size=sm")
                            .classes("ytf-btn-icon")
                            .tooltip("Ripeti")
                        )

                    # Desktop volume control
                    with ui.row().classes("ytf-desktop-flex w-full items-center justify-end gap-2"):
                        ui.icon("volume_up", color="grey").classes("text-base")
                        ui.slider(min=0, max=1, step=0.05, value=1.0).on(
                            "update:model-value",
                            lambda e: ui.run_javascript(f"window.ytfPlayer && window.ytfPlayer.setVolume({float(e.args or 1.0)})"),
                        ).props("dense color=primary").classes("w-28")

                # 3. Search, Filter, Sort & Quick Actions Bar
                with ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-4 gap-3"):
                    with ui.element("div").classes("w-full flex flex-col sm:flex-row items-stretch sm:items-center gap-2"):
                        player_search_input = (
                            ui.input(placeholder="Cerca brano, artista o album...")
                            .props("outlined dense dark clearable")
                            .classes("w-full sm:flex-1")
                        )
                        player_search_input.on(
                            "update:model-value",
                            lambda e: _on_player_search_change(str(e.args or "")),
                        )

                        with ui.row().classes("w-full sm:w-auto items-center gap-2 flex-wrap"):
                            player_fav_filter = (
                                ui.toggle(
                                    {"all": "Tutti", "fav": "Preferiti"},
                                    value="all",
                                    on_change=lambda e: _on_player_fav_filter(e.value == "fav"),
                                )
                                .props("dense no-caps unelevated toggle-color=primary")
                                .classes("ytf-segmented flex-1 sm:flex-initial")
                            )
                            player_sort_select = (
                                ui.select(
                                    {
                                        "title": "Alfabetico",
                                        "artist": "Artista",
                                        "duration": "Durata",
                                        "recent": "Recenti",
                                    },
                                    value=p_pref["sort_by"],
                                    on_change=lambda e: _on_player_sort_change(str(e.value or "title")),
                                )
                                .props("outlined dense dark")
                                .classes("w-32")
                            )
                            player_sort_dir_btn = (
                                ui.button(
                                    icon="arrow_downward" if p_pref["sort_desc"] else "arrow_upward",
                                    on_click=lambda: _toggle_player_sort_dir(),
                                )
                                .props("unelevated dense")
                                .classes("ytf-btn-action min-h-[38px] px-2.5")
                                .tooltip("Inverti ordine")
                            )

                    with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                        player_count_lbl = ui.label("Apri la tab Player per caricare la libreria.").classes("text-xs text-gray-400")
                        with ui.row().classes("items-center gap-2"):
                            ui.button("Riproduci tutto", icon="play_arrow", on_click=lambda: _play_all(shuffled=False)).props(
                                "unelevated dense no-caps size=sm color=primary"
                            ).classes("ytf-btn-primary px-3 min-h-[34px]")
                            ui.button("Casuale", icon="shuffle", on_click=lambda: _play_all(shuffled=True)).props(
                                "unelevated dense no-caps size=sm"
                            ).classes("ytf-btn-action px-3 min-h-[34px]")

                # 4. Paginated Track List
                player_tracks_container = ui.column().classes("w-full gap-1.5")

                # ---------------------------------------------------------------
                # Player Helpers
                # ---------------------------------------------------------------
                def _render_player_recent_dirs() -> None:
                    player_recent_row.clear()
                    current_key = os.path.normcase(os.path.normpath(p_pref["player_dir"]))
                    with player_recent_row:
                        ui.label("Cartelle:").classes("text-xs text-gray-400")
                        for path in p_pref.get("player_recent_dirs", []):
                            norm = os.path.normpath(path)
                            label = os.path.basename(norm) or norm
                            is_active = os.path.normcase(norm) == current_key
                            btn = ui.button(
                                label,
                                icon="folder" if is_active else "history",
                                on_click=lambda p=norm: asyncio.create_task(_set_player_folder(p)),
                            ).props("unelevated dense no-caps size=sm").classes(
                                f"text-xs px-2.5 {'ytf-btn-primary' if is_active else 'ytf-chip'}"
                            )
                            btn.tooltip(norm)

                def _update_now_playing_ui() -> None:
                    cur: AudioTrack | None = player_runtime["current"]
                    if cur is None:
                        np_title.set_text("Nessun brano in riproduzione")
                        np_subtitle.set_text("Scegli un brano dalla libreria qui sotto")
                        np_art_img.set_visibility(False)
                        np_art_icon.set_visibility(True)
                        np_fav_btn.props("icon=favorite_border color=grey-4")
                    else:
                        np_title.set_text(cur.title)
                        sub_parts = [p for p in (cur.artist, cur.album) if p]
                        np_subtitle.set_text(" · ".join(sub_parts) if sub_parts else cur.ext)
                        if cur.has_artwork:
                            np_art_img.set_source(f"/api/player/artwork/{cur.track_id}")
                            np_art_img.set_visibility(True)
                            np_art_icon.set_visibility(False)
                        else:
                            np_art_img.set_visibility(False)
                            np_art_icon.set_visibility(True)
                        is_fav = cur.track_id in favorites_set
                        np_fav_btn.props(
                            f"icon={'favorite' if is_fav else 'favorite_border'} color={'negative' if is_fav else 'grey-4'}"
                        )

                    np_play_btn.props(f"icon={'pause' if player_runtime['is_playing'] else 'play_arrow'}")
                    np_queue_btn.set_text(f"Coda ({len(player_runtime['queue'])})")
                    np_shuffle_btn.props(f"color={'primary' if player_runtime['shuffle'] else 'grey-5'}")
                    rep = player_runtime["repeat"]
                    if rep == "one":
                        np_repeat_btn.props("icon=repeat_one color=primary")
                    elif rep == "all":
                        np_repeat_btn.props("icon=repeat color=primary")
                    else:
                        np_repeat_btn.props("icon=repeat color=grey-5")

                def _render_queue_dialog() -> None:
                    queue_scroll.clear()
                    queue: list[AudioTrack] = player_runtime["queue"]
                    qpos = int(player_runtime["queue_pos"])
                    with queue_scroll:
                        if not queue:
                            with ui.column().classes("w-full items-center justify-center py-8 gap-2"):
                                ui.icon("queue_music", color="grey").classes("text-3xl")
                                ui.label("La coda è vuota.").classes("text-sm text-gray-400")
                            return
                        with ui.column().classes("w-full gap-1"):
                            for idx, tr in enumerate(queue):
                                is_cur = idx == qpos
                                with ui.row().classes(
                                    f"w-full items-center justify-between gap-2 px-2.5 py-2 rounded {'bg-[#1A1F2E] border border-primary/50' if is_cur else 'hover:bg-[#151924]'}"
                                ):
                                    with (
                                        ui.column()
                                        .classes("gap-0 min-w-0 flex-1 cursor-pointer")
                                        .on("click", lambda _, i=idx: _play_queue_index(i))
                                    ):
                                        ui.label(f"{idx + 1}. {tr.title}").classes(
                                            f"text-sm truncate w-full {'text-primary font-semibold' if is_cur else 'text-gray-200'}"
                                        )
                                        ui.label(f"{tr.artist or 'Artista sconosciuto'} · {tr.duration_str}").classes(
                                            "text-xs text-gray-400 truncate w-full"
                                        )
                                    ui.button(
                                        icon="close",
                                        on_click=lambda i=idx: _remove_queue_item(i),
                                    ).props("flat round dense size=sm color=grey-4")

                def _open_queue_dialog() -> None:
                    _render_queue_dialog()
                    queue_dialog.open()

                def _play_queue_index(idx: int) -> None:
                    queue: list[AudioTrack] = player_runtime["queue"]
                    if not (0 <= idx < len(queue)):
                        return
                    player_runtime["queue_pos"] = idx
                    track = queue[idx]
                    player_runtime["current"] = track
                    player_runtime["is_playing"] = True
                    _update_now_playing_ui()
                    _render_tracks_list()
                    _render_queue_dialog()

                    stream_url = f"/api/player/stream/{track.track_id}"
                    art_url = f"/api/player/artwork/{track.track_id}" if track.has_artwork else ""
                    ui.run_javascript(
                        f"window.ytfPlayer && window.ytfPlayer.loadAndPlay("
                        f"{json.dumps(stream_url)}, {json.dumps(track.title)}, "
                        f"{json.dumps(track.artist)}, {json.dumps(track.album)}, {json.dumps(art_url)});"
                    )

                def _play_from_list(track: AudioTrack) -> None:
                    source = list(player_runtime["filtered"] or player_runtime["tracks"])
                    if track not in source:
                        source = [track]
                    if player_runtime["shuffle"]:
                        rest = [t for t in source if t.track_id != track.track_id]
                        random.shuffle(rest)
                        player_runtime["queue"] = [track, *rest]
                        _play_queue_index(0)
                    else:
                        player_runtime["queue"] = source
                        try:
                            start_idx = next(i for i, t in enumerate(source) if t.track_id == track.track_id)
                        except StopIteration:
                            start_idx = 0
                        _play_queue_index(start_idx)

                def _play_all(*, shuffled: bool) -> None:
                    source = list(player_runtime["filtered"] or player_runtime["tracks"])
                    if not source:
                        ui.notify("Nessun brano disponibile nella libreria.", type="warning")
                        return
                    if shuffled:
                        player_runtime["shuffle"] = True
                        random.shuffle(source)
                    player_runtime["queue"] = source
                    _play_queue_index(0)

                def _toggle_play_pause() -> None:
                    if player_runtime["current"] is None:
                        _play_all(shuffled=player_runtime["shuffle"])
                        return
                    ui.run_javascript("window.ytfPlayer && window.ytfPlayer.togglePlay();")

                def _next_track(*, auto_advance: bool = False) -> None:
                    queue: list[AudioTrack] = player_runtime["queue"]
                    if not queue:
                        return
                    pos = int(player_runtime["queue_pos"])
                    rep = player_runtime["repeat"]
                    if auto_advance and rep == "one" and 0 <= pos < len(queue):
                        _play_queue_index(pos)
                        return
                    if pos + 1 < len(queue):
                        _play_queue_index(pos + 1)
                    elif rep == "all":
                        _play_queue_index(0)
                    else:
                        player_runtime["is_playing"] = False
                        _update_now_playing_ui()

                def _prev_track() -> None:
                    queue: list[AudioTrack] = player_runtime["queue"]
                    if not queue:
                        return
                    pos = int(player_runtime["queue_pos"])
                    if pos > 0:
                        _play_queue_index(pos - 1)
                    elif player_runtime["repeat"] == "all":
                        _play_queue_index(len(queue) - 1)
                    elif 0 <= pos < len(queue):
                        _play_queue_index(pos)

                def _toggle_shuffle() -> None:
                    player_runtime["shuffle"] = not player_runtime["shuffle"]
                    cur = player_runtime["current"]
                    queue: list[AudioTrack] = list(player_runtime["queue"])
                    if player_runtime["shuffle"] and len(queue) > 1 and cur is not None:
                        rest = [t for t in queue if t.track_id != cur.track_id]
                        random.shuffle(rest)
                        player_runtime["queue"] = [cur, *rest]
                        player_runtime["queue_pos"] = 0
                    _update_now_playing_ui()

                def _cycle_repeat() -> None:
                    order = {"off": "all", "all": "one", "one": "off"}
                    player_runtime["repeat"] = order.get(player_runtime["repeat"], "off")
                    _update_now_playing_ui()

                def _add_to_queue(track: AudioTrack, *, play_next: bool = False) -> None:
                    queue: list[AudioTrack] = player_runtime["queue"]
                    if player_runtime["current"] is None and not queue:
                        player_runtime["queue"] = [track]
                        _play_queue_index(0)
                        return
                    if play_next:
                        insert_at = max(0, int(player_runtime["queue_pos"]) + 1)
                        queue.insert(insert_at, track)
                        ui.notify(f"In coda dopo questo: {track.title}", type="info")
                    else:
                        queue.append(track)
                        ui.notify(f"Aggiunto alla coda: {track.title}", type="info")
                    _update_now_playing_ui()

                def _remove_queue_item(idx: int) -> None:
                    queue: list[AudioTrack] = player_runtime["queue"]
                    if not (0 <= idx < len(queue)):
                        return
                    pos = int(player_runtime["queue_pos"])
                    queue.pop(idx)
                    if not queue:
                        player_runtime["queue_pos"] = -1
                    elif idx < pos:
                        player_runtime["queue_pos"] = pos - 1
                    elif idx == pos:
                        player_runtime["queue_pos"] = min(pos, len(queue) - 1)
                    _update_now_playing_ui()
                    _render_queue_dialog()

                def _clear_queue() -> None:
                    player_runtime["queue"] = []
                    player_runtime["queue_pos"] = -1
                    _update_now_playing_ui()
                    _render_queue_dialog()

                def _toggle_favorite(track: AudioTrack) -> None:
                    if track.track_id in favorites_set:
                        favorites_set.remove(track.track_id)
                    else:
                        favorites_set.add(track.track_id)
                    _save_player_prefs()
                    _update_now_playing_ui()
                    _apply_filters_and_render()

                def _toggle_current_favorite() -> None:
                    cur = player_runtime["current"]
                    if cur is not None:
                        _toggle_favorite(cur)

                def _apply_filters_and_render() -> None:
                    filtered = filter_tracks(
                        player_runtime["tracks"],
                        query=player_runtime["search"],
                        favorites_only=player_runtime["favorites_only"],
                        favorite_ids=favorites_set,
                    )
                    sorted_list = sort_tracks(
                        filtered,
                        sort_by=p_pref["sort_by"],
                        descending=bool(p_pref["sort_desc"]),
                    )
                    player_runtime["filtered"] = sorted_list
                    _render_tracks_list()

                def _render_tracks_list() -> None:
                    tracks: list[AudioTrack] = player_runtime["filtered"]
                    total_all = len(player_runtime["tracks"])
                    if player_runtime["scanning"]:
                        player_count_lbl.set_text("Scansione cartella in corso...")
                    elif player_runtime["scan_error"]:
                        player_count_lbl.set_text(str(player_runtime["scan_error"]))
                    else:
                        player_count_lbl.set_text(f"{len(tracks)} brani mostrati (su {total_all} totali)")

                    cur_id = player_runtime["current"].track_id if player_runtime["current"] else None
                    limit = int(player_runtime["page_limit"])
                    visible = tracks[:limit]

                    player_tracks_container.clear()
                    with player_tracks_container:
                        if not player_runtime["loaded_once"] and not player_runtime["scanning"]:
                            with ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-6 items-center text-center"):
                                ui.label("Caricamento libreria...").classes("text-sm text-gray-400")
                            return

                        if not visible:
                            with ui.card().classes("w-full bg-[#0E1015] border border-[#262B38] shadow-lg shadow-black/60 p-8 items-center text-center gap-2"):
                                ui.icon("music_off", color="grey").classes("text-4xl")
                                ui.label(
                                    "Nessun brano trovato con i filtri attuali."
                                    if total_all > 0
                                    else "Nessun file audio trovato nella cartella selezionata."
                                ).classes("text-sm text-gray-400")
                            return

                        for track in visible:
                            is_playing = track.track_id == cur_id
                            is_fav = track.track_id in favorites_set
                            with ui.card().classes(
                                f"w-full p-2.5 border transition-colors {'bg-[#1A1F2E] border-primary/70' if is_playing else 'bg-[#0E1015] border-[#262B38] hover:bg-[#151924]'}"
                            ):
                                with ui.row().classes("w-full items-center justify-between gap-2.5 no-wrap"):
                                    with (
                                        ui.row()
                                        .classes("items-center gap-2.5 min-w-0 flex-1 cursor-pointer no-wrap")
                                        .on("click", lambda _, t=track: _play_from_list(t))
                                    ):
                                        if track.has_artwork:
                                            ui.html(
                                                f'<img src="/api/player/artwork/{track.track_id}" loading="lazy" '
                                                'class="w-11 h-11 rounded-md object-cover bg-[#07080B] shrink-0" />',
                                                sanitize=False,
                                            )
                                        else:
                                            with ui.element("div").classes(
                                                "w-11 h-11 rounded-md bg-[#07080B] border border-[#232734] flex items-center justify-center shrink-0"
                                            ):
                                                ui.icon(
                                                    "equalizer" if is_playing else "music_note",
                                                    color="primary" if is_playing else "grey",
                                                ).classes("text-xl")

                                        with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                            ui.label(track.title).classes(
                                                f"text-sm truncate w-full {'text-primary font-semibold' if is_playing else 'text-white font-medium'}"
                                            )
                                            meta_parts = [p for p in (track.artist, track.album, track.duration_str, track.ext) if p]
                                            ui.label(" · ".join(meta_parts)).classes("text-xs text-gray-400 truncate w-full")

                                    with ui.row().classes("items-center gap-0.5 shrink-0"):
                                        ui.button(
                                            icon="favorite" if is_fav else "favorite_border",
                                            on_click=lambda t=track: _toggle_favorite(t),
                                        ).props(f"flat round dense color={'negative' if is_fav else 'grey-4'}").tooltip("Preferito")
                                        ui.button(
                                            icon="queue_play_next",
                                            on_click=lambda t=track: _add_to_queue(t, play_next=True),
                                        ).props("flat round dense color=grey-4").tooltip("Riproduci dopo")
                                        ui.button(
                                            icon="playlist_add",
                                            on_click=lambda t=track: _add_to_queue(t, play_next=False),
                                        ).props("flat round dense color=grey-4").tooltip("Aggiungi alla coda")

                        if len(tracks) > limit:
                            remaining = len(tracks) - limit
                            with ui.row().classes("w-full justify-center pt-2"):
                                ui.button(
                                    f"Mostra altri {min(60, remaining)} brani ({remaining} rimanenti)",
                                    on_click=lambda: (
                                        player_runtime.update({"page_limit": limit + 60}),
                                        _render_tracks_list(),
                                    ),
                                ).props("unelevated no-caps").classes("ytf-btn-action min-h-[40px] px-4")

                async def _scan_player_library(*, force: bool = False) -> None:
                    if player_runtime["scanning"]:
                        return
                    if player_runtime["loaded_once"] and not force:
                        return
                    player_runtime["scanning"] = True
                    player_runtime["scan_error"] = None
                    _render_tracks_list()

                    tracks, err = await asyncio.to_thread(
                        scan_audio_folder,
                        p_pref["player_dir"],
                        bool(p_pref["recursive"]),
                        music_root,
                    )
                    with PLAYER_TRACKS_LOCK:
                        for tr in tracks:
                            PLAYER_TRACK_MAP[tr.track_id] = tr.path

                    player_runtime["tracks"] = tracks
                    player_runtime["loaded_once"] = True
                    player_runtime["scanning"] = False
                    player_runtime["scan_error"] = err
                    player_runtime["page_limit"] = 60
                    _apply_filters_and_render()

                async def _set_player_folder(folder_path: str) -> None:
                    safe_path, err = resolve_safe_music_path(folder_path, music_root)
                    if err or not safe_path:
                        ui.notify(err or "Accesso consentito solo alla cartella Musica.", type="warning")
                        return
                    p_pref["player_dir"] = safe_path
                    _add_player_recent_dir(safe_path)
                    _save_player_prefs()
                    player_folder_lbl.set_text(safe_path)
                    _render_player_recent_dirs()
                    await _scan_player_library(force=True)

                def _open_player_folder_picker() -> None:
                    picker = FolderPickerDialog(
                        initial_path=p_pref["player_dir"],
                        recent_dirs=list(p_pref.get("player_recent_dirs", [])),
                        on_select=lambda p: asyncio.create_task(_set_player_folder(p)),
                        root_dir=music_root,
                    )
                    picker.open()

                async def _pick_player_folder_native() -> None:
                    selected, err = await asyncio.to_thread(_pick_folder_native_windows, p_pref["player_dir"])
                    if selected:
                        await _set_player_folder(selected)
                    elif err:
                        ui.notify(err, type="warning")
                        _open_player_folder_picker()

                def _on_player_search_change(query: str) -> None:
                    player_runtime["search"] = query
                    player_runtime["page_limit"] = 60
                    _apply_filters_and_render()

                def _on_player_fav_filter(only_favs: bool) -> None:
                    player_runtime["favorites_only"] = only_favs
                    player_runtime["page_limit"] = 60
                    _apply_filters_and_render()

                def _on_player_sort_change(sort_key: str) -> None:
                    p_pref["sort_by"] = sort_key
                    _save_player_prefs()
                    _apply_filters_and_render()

                def _toggle_player_sort_dir() -> None:
                    p_pref["sort_desc"] = not bool(p_pref["sort_desc"])
                    player_sort_dir_btn.props(
                        f"icon={'arrow_downward' if p_pref['sort_desc'] else 'arrow_upward'}"
                    )
                    _save_player_prefs()
                    _apply_filters_and_render()

                ui.on("ytfetch-track-ended", lambda: _next_track(auto_advance=True))
                ui.on("ytfetch-media-next", lambda: _next_track(auto_advance=False))
                ui.on("ytfetch-media-prev", lambda: _prev_track())
                ui.on(
                    "ytfetch-play-state",
                    lambda e: (
                        player_runtime.update({"is_playing": bool((e.args or {}).get("playing", False))}),
                        _update_now_playing_ui(),
                    ),
                )

                _render_player_recent_dirs()
                _update_now_playing_ui()

                def _on_player_enter() -> None:
                    if not player_runtime["loaded_once"]:
                        asyncio.create_task(_scan_player_library())

                tab_callbacks["on_player_enter"] = _on_player_enter

    # Mobile Bottom Navigation Bar
    with ui.footer(fixed=True).classes("ytf-mobile-only bg-[#08090C] border-t border-[#232734] p-0 pb-[env(safe-area-inset-bottom)]"):
        with (
            ui.tabs(on_change=lambda e: _on_tab_changed(e.value))
            .props("align=justify dense active-color=primary indicator-color=primary no-caps")
            .classes("w-full") as mobile_tabs
        ):
            ui.tab("download", label="Download", icon="download")
            ui.tab("player", label="Player", icon="play_circle")
            ui.tab("settings", label="Opzioni", icon="tune")
            ui.tab("history", label="Cronologia", icon="history")
        mobile_tabs.bind_value(nav_state, "tab")

    # -----------------------------------------------------------------------
    # Preview & Download Execution Logic
    # -----------------------------------------------------------------------
    def _render_preview(info: dict[str, Any]) -> None:
        preview_card.set_visibility(True)
        preview_title.set_text(info.get("title") or "Titolo sconosciuto")
        uploader = info.get("uploader") or "YouTube"
        duration = info.get("duration_str") or "--"
        is_pl = bool(info.get("is_playlist"))
        count = int(info.get("entry_count") or 1)

        preview_meta.set_text(f"Canale: {uploader}" if is_pl else f"Canale: {uploader} · Durata: {duration}")
        preview_type_badge.set_text("Playlist / Mix" if is_pl else "Brano singolo")
        preview_count_badge.set_text(f"{count} brani" if is_pl else duration)

        thumb = info.get("thumbnail") or ""
        preview_thumb.set_source(thumb)
        preview_thumb.set_visibility(bool(thumb))

        show_playlist_hint = bool(info.get("has_playlist_param")) and not bool(state.get("download_playlist"))
        playlist_hint_banner.set_visibility(show_playlist_hint)

        entries = info.get("entries") or []
        playlist_entries_col.clear()
        if is_pl and entries:
            playlist_entries_exp.set_visibility(True)
            with playlist_entries_col:
                for entry in entries:
                    with ui.row().classes("w-full items-center justify-between gap-2 px-2 py-1 rounded hover:bg-[#151924]"):
                        ui.label(f"{entry['index']:02d}. {entry['title']}").classes("text-xs text-gray-200 truncate flex-1")
                        ui.label(entry.get("duration_str") or "--").classes("text-xs text-gray-500 shrink-0")
        else:
            playlist_entries_exp.set_visibility(False)

    async def run_preview() -> None:
        url = (url_input.value or "").strip()
        if not url:
            ui.notify("Incolla prima un URL YouTube.", type="warning")
            return

        preview_btn.disable()
        preview_btn.props("loading")
        try:
            info = await asyncio.to_thread(fetch_media_info, url, _current_settings_obj())
            _render_preview(info)
            _log_event(
                "PREVIEW",
                client_info,
                f"'{info.get('title')}' ({info.get('entry_count', 1)} brani) | {url}",
            )
        except Exception as exc:
            _log_event("ERROR", client_info, f"Anteprima fallita ({url}): {exc}")
            ui.notify(f"Errore anteprima: {exc}", type="negative")
        finally:
            preview_btn.enable()
            preview_btn.props(remove="loading")

    def _sync_progress_ui() -> None:
        with progress_lock:
            snap = dict(progress_state)

        phase = snap["phase"]
        if phase == "downloading":
            progress_status_lbl.set_text("Download in corso...")
        elif phase == "processing":
            pp = snap.get("postprocessor_name") or "Conversione audio"
            progress_status_lbl.set_text(f"Elaborazione: {pp}...")
        elif phase == "finished":
            progress_status_lbl.set_text("Completato!")
        else:
            progress_status_lbl.set_text("Preparazione...")

        progress_title_lbl.set_text(snap.get("current_title") or "Connessione a YouTube...")
        progress_bar.value = float(snap.get("percent") or 0.0)

        total = int(snap.get("track_total") or 1)
        idx = int(snap.get("track_index") or 1)
        if total > 1:
            progress_track_lbl.set_text(f"Brano {idx} di {total} ({snap.get('percent_str', '0%')})")
        else:
            progress_track_lbl.set_text(f"Avanzamento: {snap.get('percent_str', '0%')}")

        progress_stats_lbl.set_text(f"Velocità: {snap.get('speed_str', '--')} · ETA: {snap.get('eta_str', '--')}")

    progress_timer = ui.timer(0.25, _sync_progress_ui, active=False)

    logged_tracks: set[tuple[int, str]] = set()

    def _on_progress_callback(payload: dict[str, Any]) -> None:
        track_to_log: tuple[int, int, str] | None = None
        with progress_lock:
            progress_state.update(payload)
            if payload.get("phase") == "downloading":
                idx = int(payload.get("track_index") or 1)
                total = int(payload.get("track_total") or 1)
                title = str(payload.get("current_title") or "").strip()
                if title and title not in ("Recupero informazioni...", "Preparazione download..."):
                    key = (idx, title)
                    if key not in logged_tracks:
                        logged_tracks.add(key)
                        track_to_log = (idx, total, title)
        if track_to_log is not None:
            idx, total, title = track_to_log
            prefix = f"Brano {idx}/{total}: " if total > 1 else "Brano: "
            _log_event("TRACK", client_info, f"{prefix}'{title}'")

    def _cancel_download() -> None:
        cancel_event.set()
        cancel_btn.disable()
        _log_event("CANCEL", client_info, "Richiesta annullamento download")
        ui.notify("Annullamento in corso...", type="warning")

    cancel_btn.on_click(_cancel_download)

    async def start_download() -> None:
        if runtime_state["downloading"]:
            return
        url = (url_input.value or "").strip()
        if not url:
            ui.notify("Incolla prima un URL YouTube.", type="warning")
            return

        settings_obj = _current_settings_obj()
        delivery_mode = "local" if is_local_admin else settings_obj.delivery_mode
        _persist_state(add_recent=(delivery_mode in ("local", "both")))

        dl_temp_dir: str | None = None
        exec_settings = settings_obj
        if delivery_mode == "client":
            dl_temp_dir = tempfile.mkdtemp(prefix="ytfetch_dl_")
            exec_settings = replace(settings_obj, download_dir=dl_temp_dir, skip_existing=False)

        kind = "playlist" if exec_settings.download_playlist else "singolo"
        dest_label = "client" if delivery_mode == "client" else exec_settings.download_dir
        _log_event(
            "DOWNLOAD",
            client_info,
            f"Avvio (mode={delivery_mode}, {exec_settings.audio_format.upper()} {exec_settings.audio_quality}, {kind}, dest={dest_label}) | {url}",
        )

        runtime_state["downloading"] = True
        runtime_state["last_download_token"] = None
        runtime_state["last_download_filename"] = None
        cancel_event.clear()
        download_btn.disable()
        preview_btn.disable()
        cancel_btn.enable()
        result_banner.set_visibility(False)

        with progress_lock:
            logged_tracks.clear()
            progress_state.update(
                {
                    "active": True,
                    "phase": "preparing",
                    "percent": 0.0,
                    "percent_str": "0%",
                    "speed_str": "--",
                    "eta_str": "--",
                    "current_title": "Recupero informazioni...",
                    "track_index": 1,
                    "track_total": 1,
                    "postprocessor_name": "",
                }
            )

        progress_card.set_visibility(True)
        _sync_progress_ui()
        progress_timer.activate()

        # Fetch quick preview in background before/during download so UI shows thumbnail
        try:
            info = await asyncio.to_thread(fetch_media_info, url, exec_settings)
            _render_preview(info)
        except Exception:
            pass

        result: DownloadResult = await asyncio.to_thread(
            download_audio,
            url,
            exec_settings,
            _on_progress_callback,
            cancel_event,
        )

        progress_timer.deactivate()
        _sync_progress_ui()
        progress_card.set_visibility(False)
        runtime_state["downloading"] = False
        download_btn.enable()
        preview_btn.enable()

        result_banner.set_visibility(True)
        if result.success:
            client_token: str | None = None
            client_filename: str | None = None
            artifact_error: str | None = None

            if delivery_mode in ("client", "both"):
                try:
                    artifact_path, filename, zip_temp_dir = await asyncio.to_thread(
                        prepare_client_artifact,
                        result.files,
                        result.title,
                    )
                    temp_dirs = [d for d in (dl_temp_dir, zip_temp_dir) if d]
                    client_token = _register_client_artifact(artifact_path, filename, temp_dirs)
                    client_filename = filename
                    runtime_state["last_download_token"] = client_token
                    runtime_state["last_download_filename"] = client_filename
                    ui.download(f"/api/file/{client_token}", filename=client_filename)
                except Exception as exc:
                    artifact_error = str(exc)
                    _cleanup_temp_dir(dl_temp_dir)

            if artifact_error:
                result_icon.props("name=error color=negative")
                result_heading.set_text("Errore nella preparazione del file per il dispositivo")
                result_detail.set_text(artifact_error)
                result_download_btn.set_visibility(False)
                result_open_btn.set_visibility(delivery_mode in ("local", "both"))
                _log_event("ERROR", client_info, f"Packaging dispositivo fallito: {artifact_error}")
                _record_history(
                    title=result.title or url,
                    audio_format=settings_obj.audio_format,
                    download_dir="Dispositivo client" if delivery_mode == "client" else result.download_dir,
                    status="error",
                    error=artifact_error,
                    delivery_mode=delivery_mode,
                )
                ui.notify("Errore durante l'invio al dispositivo.", type="negative")
            else:
                result_icon.props("name=check_circle color=positive")
                if result.is_playlist:
                    result_heading.set_text(f"Playlist completata: {result.title} ({result.total_count} brani)")
                else:
                    result_heading.set_text(f"Scaricato: {result.title}")

                if delivery_mode == "client":
                    result_detail.set_text(f"Inviato al dispositivo: {client_filename}")
                    _log_event("DONE", client_info, f"'{result.title}' ({result.total_count} brani) -> inviato '{client_filename}'")
                elif delivery_mode == "both":
                    detail_path = result.files[0] if len(result.files) == 1 else result.download_dir
                    runtime_state["last_saved_dir"] = (
                        os.path.dirname(result.files[0]) if result.files else result.download_dir
                    )
                    result_detail.set_text(f"Salvato in: {detail_path} · Inviato: {client_filename}")
                    _log_event("DONE", client_info, f"'{result.title}' -> PC '{detail_path}' + client '{client_filename}'")
                else:
                    detail_path = result.files[0] if len(result.files) == 1 else result.download_dir
                    runtime_state["last_saved_dir"] = (
                        os.path.dirname(result.files[0]) if result.files else result.download_dir
                    )
                    result_detail.set_text(f"Salvato in: {detail_path}")
                    _log_event("DONE", client_info, f"'{result.title}' -> salvato in '{detail_path}'")

                result_download_btn.set_visibility(bool(client_token))
                result_open_btn.set_visibility(delivery_mode in ("local", "both"))
                if delivery_mode in ("local", "both"):
                    player_runtime["loaded_once"] = False
                _record_history(
                    title=result.title,
                    audio_format=settings_obj.audio_format,
                    download_dir="Dispositivo client" if delivery_mode == "client" else result.download_dir,
                    status="success",
                    is_playlist=result.is_playlist,
                    total_count=result.total_count,
                    delivery_mode=delivery_mode,
                    download_token=client_token,
                    download_filename=client_filename,
                )
                ui.notify(
                    "Download inviato al dispositivo!" if delivery_mode == "client" else "Download completato!",
                    type="positive",
                )
        elif result.cancelled:
            _cleanup_temp_dir(dl_temp_dir)
            _log_event("CANCEL", client_info, f"Download annullato: '{result.title or url}'")
            result_icon.props("name=cancel color=warning")
            result_heading.set_text("Download annullato")
            result_detail.set_text(result.error or "Operazione interrotta dall'utente.")
            result_download_btn.set_visibility(False)
            result_open_btn.set_visibility(False)
            _record_history(
                title=result.title or url,
                audio_format=settings_obj.audio_format,
                download_dir="Dispositivo client" if delivery_mode == "client" else result.download_dir,
                status="cancelled",
                error=result.error,
                delivery_mode=delivery_mode,
            )
            ui.notify("Download annullato.", type="warning")
        else:
            _cleanup_temp_dir(dl_temp_dir)
            _log_event("ERROR", client_info, f"Download fallito ({url}): {result.error}")
            result_icon.props("name=error color=negative")
            result_heading.set_text("Errore durante il download")
            result_detail.set_text(result.error or "Errore sconosciuto.")
            result_download_btn.set_visibility(False)
            result_open_btn.set_visibility(False)
            _record_history(
                title=result.title or url,
                audio_format=settings_obj.audio_format,
                download_dir="Dispositivo client" if delivery_mode == "client" else result.download_dir,
                status="error",
                error=result.error,
                delivery_mode=delivery_mode,
            )
            ui.notify("Errore durante il download.", type="negative")

        _render_history()

    preview_btn.on_click(run_preview)
    download_btn.on_click(start_download)
    url_input.on("keydown.enter", start_download)

    # Initial UI sync
    _refresh_dynamic_summaries()
    _render_history()


if __name__ in {"__main__", "__mp_main__"}:
    host = os.environ.get("YTFETCH_HOST", "0.0.0.0").strip() or "0.0.0.0"
    port = int(os.environ.get("YTFETCH_PORT", "5000"))
    ip = get_lan_ip()
    print("Starting ytFetch server...")
    print(f"Local access:   http://127.0.0.1:{port}")
    print(f"Network access: http://{ip}:{port}")
    print(f"API example:    http://{ip}:{port}/download?url=YOUR_YOUTUBE_URL")
    ui.run(
        host=host,
        port=port,
        title="ytFetch - YouTube Audio Downloader",
        favicon="🎵",
        viewport="width=device-width, initial-scale=1, viewport-fit=cover",
        dark=True,
        language="it",
        reload=False,
        show=False,
    )
