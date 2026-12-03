"""ytFetch - Modern YouTube Audio Downloader powered by NiceGUI and yt-dlp."""

from __future__ import annotations

import asyncio
import ctypes
import mimetypes
import os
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
from fastapi.responses import FileResponse, JSONResponse
from nicegui import Client, app, ui
from starlette.background import BackgroundTask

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
    clear_history,
    cookies_file_exists,
    load_history,
    load_settings,
    reset_settings,
    save_history,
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

DOWNLOAD_HISTORY: list[dict[str, Any]] = load_history()
HISTORY_LOCK = threading.Lock()
CLIENT_FILE_TTL_SECONDS = 1200  # 20 minutes
PENDING_CLIENT_FILES: dict[str, dict[str, Any]] = {}
CLIENT_FILES_LOCK = threading.Lock()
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


def _extract_client_info(request: Request | None, client_id: str | None = None) -> dict[str, str]:
    """Build client IP, device label, and short session ID from a request."""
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
    return {
        "ip": ip,
        "device": device,
        "id": short_id,
        "label": f"{ip} | {device} | id:{short_id}",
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
    """Open the given folder in Windows File Explorer when running in an interactive desktop."""
    if not path or not str(path).strip():
        return False, "Nessuna cartella configurata."
    abs_path = os.path.abspath(os.path.normpath(path))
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
    "title='Seleziona cartella di destinazione'); "
    "print(p or '', end=''); r.destroy()"
)


def _pick_folder_native_windows(initial_dir: str) -> tuple[str | None, str | None]:
    """Open native Windows folder dialog via isolated tkinter subprocess."""
    if os.name != "nt":
        return None, "Selettore nativo disponibile solo su Windows locale."
    if not _is_interactive_windows_desktop():
        return (
            None,
            "Server avviato in sessione isolata: avvia ytFetch con start-ytfetch.bat per usare la finestra nativa di Windows.",
        )
    target_init = initial_dir if initial_dir and os.path.isdir(initial_dir) else os.path.expanduser("~")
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
        return (os.path.normpath(selected), None) if selected else (None, None)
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


@app.get("/api/file/{token}")
async def api_serve_client_file(token: str, request: Request):
    """Serve a prepared audio file or playlist ZIP for client browser download."""
    client_info = _extract_client_info(request)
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
    """Return video or playlist metadata as JSON."""
    client_info = _extract_client_info(request)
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
    """Download audio locally and/or stream it directly to the requesting client."""
    client_info = _extract_client_info(request)
    if not url or not url.strip():
        return JSONResponse({"error": "No 'url' query parameter provided."}, status_code=400)

    settings = load_settings()
    if folder and folder.strip():
        settings.download_dir = os.path.normpath(folder.strip())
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


@ui.page("/")
def main_page(client: Client) -> None:
    """Render the ytFetch web interface."""
    client_info = _extract_client_info(client.request, client_id=client.id)
    _log_event("CONNECT", client_info, "Sessione UI aperta")
    ui.colors(
        primary="#FF4757",
        secondary="#2F3542",
        accent="#FF6B81",
        dark="#181B22",
        dark_page="#0F1117",
        positive="#2ED573",
        negative="#FF4757",
        warning="#FFA502",
        info="#3742FA",
    )
    ui.dark_mode(True)
    ui.add_head_html(
        """
        <meta name="theme-color" content="#0F1117">
        <meta name="apple-mobile-web-app-capable" content="yes">
        <meta name="mobile-web-app-capable" content="yes">
        <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
        <style>
            html, body { overflow-x: hidden; -webkit-tap-highlight-color: transparent; }
        </style>
        """
    )
    ui.query("body").classes("bg-[#0F1117] text-gray-100 overflow-x-hidden")

    current_settings = load_settings()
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

        delivery_mode = str(state.get("delivery_mode", "local"))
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
        cleaned = (selected_path or "").strip()
        if not cleaned:
            ui.notify("Percorso cartella non valido.", type="warning")
            return
        state["download_dir"] = os.path.normpath(cleaned)
        if "folder_input" in ui_refs:
            ui_refs["folder_input"].value = state["download_dir"]
        _persist_state(add_recent=True)
        ui.notify(f"Cartella impostata: {state['download_dir']}", type="positive")

    def _open_folder_picker() -> None:
        picker = FolderPickerDialog(
            initial_path=str(state.get("download_dir", "")),
            recent_dirs=list(state.get("recent_dirs", [])),
            on_select=_apply_folder,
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
                ).props(f"{'unelevated' if is_active else 'outline'} dense size=sm color={'primary' if is_active else 'grey-5'}")
                btn.tooltip(norm).classes("text-xs")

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
                with ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-8 items-center text-center"):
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

                with ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-3.5"):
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

                        with ui.row().classes("items-center gap-1 shrink-0"):
                            tok = item.get("download_token")
                            fname = item.get("download_filename")
                            if tok and tok in active_tokens:
                                ui.button(
                                    icon="download",
                                    on_click=lambda t=tok, f=fname: ui.download(f"/api/file/{t}", filename=f),
                                ).props("flat round size=md color=primary").tooltip("Scarica sul dispositivo")
                            if item.get("delivery_mode", "local") != "client":
                                ui.button(
                                    icon="folder_open",
                                    on_click=lambda p=item["download_dir"]: _notify_open_folder(p),
                                ).props("flat round size=md color=grey-4").tooltip("Apri cartella")

    def _notify_open_folder(path: str) -> None:
        ok, msg = _open_folder_in_explorer(path)
        ui.notify(msg, type="info" if ok else "warning")

    # -----------------------------------------------------------------------
    # LAN Info Dialog
    # -----------------------------------------------------------------------
    with ui.dialog() as lan_dialog, ui.card().classes("bg-[#181B22] border border-gray-700 p-5 max-w-md w-full gap-3"):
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
            ui.button("Chiudi", on_click=lan_dialog.close).props("unelevated color=primary")

    # -----------------------------------------------------------------------
    # Header
    # -----------------------------------------------------------------------
    with ui.header().classes("bg-[#14171F] border-b border-gray-800 px-3 sm:px-4 py-2 sm:py-2.5"):
        with ui.row().classes("w-full max-w-5xl mx-auto items-center justify-between gap-2 no-wrap"):
            with ui.row().classes("items-center gap-2 min-w-0"):
                ui.icon("music_note", color="primary").classes("text-2xl sm:text-3xl shrink-0")
                with ui.column().classes("gap-0 min-w-0"):
                    ui.label("ytFetch").classes("text-base sm:text-lg font-bold tracking-tight text-white leading-tight")
                    ui.label("YouTube Audio Downloader").classes("hidden sm:block text-[11px] text-gray-400 leading-tight")

            with ui.row().classes("items-center gap-1.5 sm:gap-2 shrink-0"):
                ui_refs["header_folder_btn"] = ui.button(
                    os.path.basename(os.path.normpath(state["download_dir"])) or state["download_dir"],
                    icon="folder",
                    on_click=_open_folder_picker,
                ).props("outline dense no-caps size=sm color=grey-4").classes("max-w-[130px] sm:max-w-[220px] truncate")

                ui.button(icon="wifi", on_click=lan_dialog.open).props("flat round size=md color=grey-4").tooltip(
                    f"Accesso rete: http://{lan_ip}:5000"
                )

    # -----------------------------------------------------------------------
    # Main Content Container + Responsive Tabs (Top Desktop / Bottom Mobile)
    # -----------------------------------------------------------------------
    nav_state = {"tab": "download"}

    with ui.column().classes("w-full max-w-5xl mx-auto px-3 sm:px-4 pt-4 pb-24 sm:pb-6 gap-4"):
        with (
            ui.tabs()
            .props("align=justify indicator-color=primary active-color=primary")
            .classes("hidden sm:flex w-full bg-[#181B22] rounded-lg border border-gray-800") as desktop_tabs
        ):
            ui.tab("download", label="Download", icon="download")
            ui.tab("settings", label="Impostazioni Avanzate", icon="tune")
            ui.tab("history", label="Cronologia", icon="history")
        desktop_tabs.bind_value(nav_state, "tab")

        with ui.tab_panels(value="download").classes("w-full bg-transparent p-0") as panels:
            panels.bind_value(nav_state, "tab")
            # ===============================================================
            # TAB 1: DOWNLOAD
            # ===============================================================
            with ui.tab_panel("download").classes("p-0 gap-3 sm:gap-4 flex flex-col"):
                # 1. URL Input Card
                with ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-4 sm:p-5 gap-3"):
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
                            ).props("outline color=grey-4").classes("min-h-[44px] px-3").tooltip("Incolla dagli appunti")
                            preview_btn = (
                                ui.button("Anteprima", icon="search")
                                .props("outline color=grey-4")
                                .classes("flex-1 sm:flex-initial min-h-[44px]")
                            )
                            download_btn = (
                                ui.button("Scarica Audio", icon="download")
                                .props("unelevated color=primary")
                                .classes("flex-1 sm:flex-initial min-h-[44px] font-semibold")
                            )

                    # Quick controls bar
                    with ui.element("div").classes(
                        "w-full flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2.5 pt-2 border-t border-gray-800"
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
                            .props("spread dense no-caps unelevated toggle-color=primary color=grey-9")
                            .classes("w-full sm:w-auto")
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
                                ui_refs["summary_badge"] = ui.badge("MP3 · 192 kbps", color="secondary").classes("text-xs px-2.5 py-1")
                                ui.button(
                                    "Impostazioni",
                                    icon="tune",
                                    on_click=lambda: nav_state.update({"tab": "settings"}),
                                ).props("flat dense no-caps size=sm color=primary")

                    # Runtime delivery mode selector
                    with ui.element("div").classes(
                        "w-full flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2 pt-2 border-t border-gray-800"
                    ):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("devices", color="primary").classes("text-lg")
                            ui.label("Destinazione file:").classes("text-xs font-medium text-gray-300")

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
                            .props("spread dense no-caps unelevated toggle-color=primary color=grey-9")
                            .classes("w-full sm:w-auto")
                        )

                # 2. Destination Folder Card (visible for local / both)
                folder_card = ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-4 gap-3")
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
                                ).props("outline dense size=sm color=amber").classes("hidden sm:inline-flex").tooltip(
                                    "Apri selettore cartelle nativo di Windows"
                                )
                            ui.button("Sfoglia...", icon="drive_folder_upload", on_click=_open_folder_picker).props(
                                "unelevated dense size=sm color=secondary"
                            ).classes("min-h-[36px] px-3")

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
                            ).props("outline dense no-caps color=grey-4").classes("flex-1 sm:flex-initial min-h-[40px] px-3").tooltip(
                                "Copia percorso"
                            )

                            ui.button(
                                "Apri",
                                icon="open_in_new",
                                on_click=lambda: _notify_open_folder(state["download_dir"]),
                            ).props("outline dense no-caps color=grey-4").classes("flex-1 sm:flex-initial min-h-[40px] px-3").tooltip(
                                "Apri in Esplora File"
                            )

                    ui_refs["recent_dirs_row"] = ui.row().classes("w-full flex-wrap items-center gap-1.5")

                client_only_card = ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-4")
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
                preview_card = ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-4 gap-3")
                preview_card.set_visibility(False)
                with preview_card:
                    with ui.element("div").classes("w-full flex flex-col sm:flex-row items-start gap-3 sm:gap-4"):
                        preview_thumb = ui.image().classes("w-full sm:w-44 h-44 sm:h-28 object-cover rounded-lg bg-[#0F1117]")
                        with ui.column().classes("w-full sm:flex-1 gap-1.5 min-w-0"):
                            preview_title = ui.label("").classes("text-base font-semibold text-white leading-snug break-words")
                            preview_meta = ui.label("").classes("text-xs text-gray-400")
                            with ui.row().classes("items-center gap-2 flex-wrap"):
                                preview_type_badge = ui.badge("", color="primary").classes("text-xs")
                                preview_count_badge = ui.badge("", color="secondary").classes("text-xs")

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
                            "unelevated dense size=sm color=warning text-color=black"
                        ).classes("w-full sm:w-auto min-h-[36px]")

                    playlist_entries_exp = ui.expansion("Brani rilevati nella playlist", icon="queue_music").classes(
                        "w-full bg-[#0F1117] rounded border border-gray-800 text-sm"
                    )
                    playlist_entries_exp.set_visibility(False)
                    with playlist_entries_exp:
                        playlist_entries_col = ui.column().classes("w-full gap-1 p-2 max-h-56 overflow-y-auto")

                # 4. Live Progress & Result Card
                progress_card = ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-4 gap-3")
                progress_card.set_visibility(False)
                with progress_card:
                    with ui.row().classes("w-full items-center justify-between gap-2"):
                        with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                            progress_status_lbl = ui.label("In attesa...").classes("text-xs uppercase tracking-wider text-primary font-semibold")
                            progress_title_lbl = ui.label("").classes("text-sm font-medium text-white truncate w-full")
                        cancel_btn = ui.button("Annulla", icon="stop").props("outline dense color=negative").classes("min-h-[36px] px-3")

                    progress_bar = ui.linear_progress(value=0.0, size="10px", show_value=False, color="primary").props("rounded")
                    with ui.row().classes("w-full items-center justify-between gap-2 text-xs text-gray-400 flex-wrap"):
                        progress_track_lbl = ui.label("")
                        progress_stats_lbl = ui.label("")

                result_banner = ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-4 gap-2")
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
                                .props("unelevated dense color=primary")
                                .classes("w-full sm:w-auto min-h-[42px] px-4")
                            )
                            result_download_btn.set_visibility(False)
                            result_open_btn = (
                                ui.button(
                                    "Apri cartella",
                                    icon="folder_open",
                                    on_click=lambda: _notify_open_folder(runtime_state.get("last_saved_dir") or state["download_dir"]),
                                )
                                .props("unelevated dense color=positive text-color=black")
                                .classes("w-full sm:w-auto min-h-[42px] px-4")
                            )

            # ===============================================================
            # TAB 2: IMPOSTAZIONI AVANZATE
            # ===============================================================
            with ui.tab_panel("settings").classes("p-0 gap-4 flex flex-col"):
                with ui.element("div").classes("w-full grid grid-cols-1 md:grid-cols-2 gap-3 sm:gap-4"):
                    # Card A: Audio & Formato
                    with ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-5 gap-3"):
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

                        ui.select(
                            DELIVERY_MODES,
                            label="Modalità consegna file",
                        ).bind_value(state, "delivery_mode").on(
                            "update:model-value", lambda _: _persist_state()
                        ).props("outlined dense dark").classes("w-full")

                    # Card B: Playlist & Mix
                    with ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-5 gap-3"):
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
                    with ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-5 gap-3"):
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
                    with ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-5 gap-3"):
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
                    "w-full flex flex-col sm:flex-row items-start sm:items-center justify-between gap-2 bg-[#181B22] border border-gray-800 rounded-lg px-4 py-3"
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
                        "outline dense color=warning"
                    ).classes("w-full sm:w-auto min-h-[38px]")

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
                        "outline dense size=sm color=grey-4"
                    ).classes("min-h-[36px]")

                ui_refs["history_container"] = ui.column().classes("w-full gap-2")

    # Mobile Bottom Navigation Bar
    with ui.footer(fixed=True).classes("sm:hidden bg-[#14171F] border-t border-gray-800 p-0 pb-[env(safe-area-inset-bottom)]"):
        with (
            ui.tabs()
            .props("align=justify dense active-color=primary indicator-color=primary no-caps")
            .classes("w-full") as mobile_tabs
        ):
            ui.tab("download", label="Download", icon="download")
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
                    with ui.row().classes("w-full items-center justify-between gap-2 px-2 py-1 rounded hover:bg-[#181B22]"):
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
        delivery_mode = settings_obj.delivery_mode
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
