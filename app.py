"""ytFetch - Modern YouTube Audio Downloader powered by NiceGUI and yt-dlp."""

from __future__ import annotations

import asyncio
import os
import socket
import threading
from datetime import datetime
from typing import Any

from fastapi.responses import JSONResponse
from nicegui import app, ui

from config import (
    AUDIO_FORMATS,
    AUDIO_QUALITIES,
    FILENAME_TEMPLATES,
    LOSSLESS_FORMATS,
    PLAYER_CLIENTS,
    THUMBNAIL_SUPPORTED_FORMATS,
    DownloadSettings,
    cookies_file_exists,
    load_settings,
    reset_settings,
    save_settings,
)
from downloader import DownloadResult, download_audio, fetch_media_info, url_has_playlist_param
from folder_picker import FolderPickerDialog

DOWNLOAD_HISTORY: list[dict[str, Any]] = []
HISTORY_MAX_ITEMS = 50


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


def _open_folder_in_explorer(path: str) -> tuple[bool, str]:
    """Open the given folder in the OS file explorer when running locally."""
    if not path:
        return False, "Nessuna cartella configurata."
    normalized = os.path.normpath(path)
    try:
        os.makedirs(normalized, exist_ok=True)
        if os.name == "nt":
            os.startfile(normalized)  # type: ignore[attr-defined]
            return True, f"Cartella aperta: {normalized}"
        return False, f"Percorso cartella: {normalized}"
    except Exception as exc:
        return False, f"Impossibile aprire la cartella: {exc}"


def _record_history(
    title: str,
    audio_format: str,
    download_dir: str,
    status: str,
    is_playlist: bool = False,
    total_count: int = 1,
    error: str | None = None,
) -> None:
    """Prepend a download entry to the in-memory session history."""
    DOWNLOAD_HISTORY.insert(
        0,
        {
            "title": title or "Senza titolo",
            "format": audio_format.upper(),
            "download_dir": download_dir,
            "status": status,
            "is_playlist": is_playlist,
            "total_count": total_count,
            "error": error,
            "timestamp": datetime.now().strftime("%H:%M:%S"),
        },
    )
    if len(DOWNLOAD_HISTORY) > HISTORY_MAX_ITEMS:
        del DOWNLOAD_HISTORY[HISTORY_MAX_ITEMS:]


# ---------------------------------------------------------------------------
# Backward-compatible REST endpoints for network/shortcut usage
# ---------------------------------------------------------------------------


@app.get("/info")
async def api_info(url: str | None = None) -> JSONResponse:
    """Return video or playlist metadata as JSON."""
    if not url or not url.strip():
        return JSONResponse({"error": "No 'url' query parameter provided."}, status_code=400)

    settings = load_settings()
    try:
        info = await asyncio.to_thread(fetch_media_info, url.strip(), settings)
        return JSONResponse(info, status_code=200)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@app.get("/download")
async def api_download(
    url: str | None = None,
    folder: str | None = None,
    playlist: str | None = None,
) -> JSONResponse:
    """Download audio to disk using saved settings and optional query overrides."""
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

    result = await asyncio.to_thread(download_audio, url.strip(), settings)
    if result.success:
        _record_history(
            title=result.title,
            audio_format=settings.audio_format,
            download_dir=result.download_dir,
            status="success",
            is_playlist=result.is_playlist,
            total_count=result.total_count,
        )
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

    _record_history(
        title=result.title or url.strip(),
        audio_format=settings.audio_format,
        download_dir=result.download_dir,
        status="error",
        error=result.error,
    )
    return JSONResponse({"error": result.error or "Failed to download the audio file."}, status_code=500)


# ---------------------------------------------------------------------------
# NiceGUI Web Application
# ---------------------------------------------------------------------------


@ui.page("/")
def main_page() -> None:
    """Render the ytFetch web interface."""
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
    ui.query("body").classes("bg-[#0F1117] text-gray-100")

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
    runtime_state: dict[str, Any] = {"downloading": False}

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

        folder = str(state.get("download_dir", ""))
        folder_short = os.path.basename(os.path.normpath(folder)) or folder
        if "header_folder_btn" in ui_refs:
            ui_refs["header_folder_btn"].set_text(folder_short)
            ui_refs["header_folder_btn"].tooltip(folder)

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
        with container:
            if not DOWNLOAD_HISTORY:
                with ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-8 items-center text-center"):
                    ui.icon("history", color="grey").classes("text-4xl mb-2")
                    ui.label("Nessun download nella sessione corrente.").classes("text-gray-400 text-sm")
                return

            for item in DOWNLOAD_HISTORY:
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

                        ui.button(
                            icon="folder_open",
                            on_click=lambda p=item["download_dir"]: _notify_open_folder(p),
                        ).props("flat round dense color=grey-4").tooltip("Apri cartella")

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
    with ui.header().classes("bg-[#14171F] border-b border-gray-800 px-4 py-2.5"):
        with ui.row().classes("w-full max-w-5xl mx-auto items-center justify-between gap-2"):
            with ui.row().classes("items-center gap-2.5"):
                ui.icon("music_note", color="primary").classes("text-3xl")
                with ui.column().classes("gap-0"):
                    ui.label("ytFetch").classes("text-lg font-bold tracking-tight text-white leading-tight")
                    ui.label("YouTube Audio Downloader").classes("text-[11px] text-gray-400 leading-tight")

            with ui.row().classes("items-center gap-2"):
                ui_refs["header_folder_btn"] = ui.button(
                    os.path.basename(os.path.normpath(state["download_dir"])) or state["download_dir"],
                    icon="folder",
                    on_click=_open_folder_picker,
                ).props("outline dense no-caps size=sm color=grey-4").classes("max-w-[200px] truncate")

                ui.button(icon="wifi", on_click=lan_dialog.open).props("flat round dense color=grey-4").tooltip(
                    f"Accesso rete: http://{lan_ip}:5000"
                )

    # -----------------------------------------------------------------------
    # Main Content Container + Tabs
    # -----------------------------------------------------------------------
    with ui.column().classes("w-full max-w-5xl mx-auto px-4 py-5 gap-4"):
        with ui.tabs().classes("w-full bg-[#181B22] rounded-lg border border-gray-800") as tabs:
            tab_download = ui.tab("Download", icon="download")
            tab_settings = ui.tab("Impostazioni Avanzate", icon="tune")
            tab_history = ui.tab("Cronologia", icon="history")

        with ui.tab_panels(tabs, value=tab_download).classes("w-full bg-transparent p-0"):
            # ===============================================================
            # TAB 1: DOWNLOAD
            # ===============================================================
            with ui.tab_panel(tab_download).classes("p-0 gap-4 flex flex-col"):
                # 1. URL Input Card
                with ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-5 gap-3"):
                    ui.label("Link YouTube o YouTube Music").classes("text-sm font-semibold text-gray-200")
                    with ui.row().classes("w-full items-center gap-2 no-wrap flex-col sm:flex-row"):
                        url_input = (
                            ui.input(placeholder="Incolla qui l'URL del brano, playlist o mix...")
                            .props("outlined dark clearable")
                            .classes("w-full sm:flex-1")
                        )
                        with ui.row().classes("w-full sm:w-auto gap-2 shrink-0"):
                            preview_btn = ui.button("Anteprima", icon="search").props("outline color=grey-4").classes("flex-1 sm:flex-initial")
                            download_btn = ui.button("Scarica Audio", icon="download").props("unelevated color=primary").classes("flex-1 sm:flex-initial font-semibold")

                    # Quick controls bar
                    with ui.row().classes("w-full items-center justify-between gap-3 pt-2 border-t border-gray-800 flex-wrap"):
                        with ui.row().classes("items-center gap-3 flex-wrap"):
                            def _on_quick_mode_change(e: Any) -> None:
                                is_pl = e.value == "playlist"
                                if bool(state.get("download_playlist")) != is_pl:
                                    state["download_playlist"] = is_pl
                                    _persist_state()

                            ui_refs["quick_mode_toggle"] = ui.toggle(
                                {"single": "Brano singolo", "playlist": "Playlist / Mix"},
                                value="playlist" if state["download_playlist"] else "single",
                                on_change=_on_quick_mode_change,
                            ).props("dense no-caps unelevated toggle-color=primary color=grey-9")

                            ui.switch("Metadati").bind_value(state, "embed_metadata").on(
                                "update:model-value", lambda _: _persist_state()
                            ).props("dense color=primary")

                            ui.switch("Copertina").bind_value(state, "embed_thumbnail").on(
                                "update:model-value", lambda _: _persist_state()
                            ).props("dense color=primary")

                        with ui.row().classes("items-center gap-2"):
                            ui_refs["summary_badge"] = ui.badge("MP3 · 192 kbps", color="secondary").classes("text-xs px-2.5 py-1")
                            ui.button(
                                "Altre impostazioni",
                                icon="tune",
                                on_click=lambda: tabs.set_value(tab_settings),
                            ).props("flat dense no-caps size=sm color=primary")

                # 2. Destination Folder Card
                with ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-4 gap-3"):
                    with ui.row().classes("w-full items-center justify-between"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("folder_open", color="amber").classes("text-xl")
                            ui.label("Cartella di destinazione").classes("text-sm font-semibold text-gray-200")
                        ui.button("Sfoglia...", icon="drive_folder_upload", on_click=_open_folder_picker).props(
                            "unelevated dense size=sm color=secondary"
                        )

                    with ui.row().classes("w-full items-center gap-2 no-wrap"):
                        folder_input = (
                            ui.input(value=state["download_dir"], placeholder="Percorso cartella di download...")
                            .props("outlined dense dark")
                            .classes("flex-1 text-sm")
                        )
                        ui_refs["folder_input"] = folder_input
                        folder_input.on("keydown.enter", lambda: _apply_folder(folder_input.value))
                        folder_input.on("blur", lambda: _apply_folder(folder_input.value) if folder_input.value != state["download_dir"] else None)

                        ui.button(
                            icon="open_in_new",
                            on_click=lambda: _notify_open_folder(state["download_dir"]),
                        ).props("outline dense color=grey-4").tooltip("Apri in Esplora File")

                    ui_refs["recent_dirs_row"] = ui.row().classes("w-full flex-wrap items-center gap-1.5")

                # 3. Preview Card (hidden until fetched)
                preview_card = ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-4 gap-3")
                preview_card.set_visibility(False)
                with preview_card:
                    with ui.row().classes("w-full items-start gap-4 flex-col sm:flex-row"):
                        preview_thumb = ui.image().classes("w-full sm:w-44 h-28 object-cover rounded-lg bg-[#0F1117]")
                        with ui.column().classes("flex-1 gap-1.5 min-w-0"):
                            preview_title = ui.label("").classes("text-base font-semibold text-white leading-snug")
                            preview_meta = ui.label("").classes("text-xs text-gray-400")
                            with ui.row().classes("items-center gap-2 flex-wrap"):
                                preview_type_badge = ui.badge("", color="primary").classes("text-xs")
                                preview_count_badge = ui.badge("", color="secondary").classes("text-xs")

                    playlist_hint_banner = ui.row().classes(
                        "w-full items-center justify-between gap-2 bg-amber-950/40 border border-amber-700/60 rounded px-3 py-2"
                    )
                    playlist_hint_banner.set_visibility(False)
                    with playlist_hint_banner:
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("playlist_play", color="warning").classes("text-xl")
                            ui.label(
                                "Questo link contiene una Playlist/Mix, ma al momento sei in modalità 'Brano singolo'."
                            ).classes("text-xs text-amber-200")

                        def _switch_to_playlist_and_preview() -> None:
                            state["download_playlist"] = True
                            _persist_state()
                            asyncio.create_task(run_preview())

                        ui.button("Passa a Playlist", on_click=_switch_to_playlist_and_preview).props(
                            "unelevated dense size=sm color=warning text-color=black"
                        )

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
                        cancel_btn = ui.button("Annulla", icon="stop").props("outline dense color=negative")

                    progress_bar = ui.linear_progress(value=0.0, size="10px", show_value=False, color="primary").props("rounded")
                    with ui.row().classes("w-full items-center justify-between text-xs text-gray-400"):
                        progress_track_lbl = ui.label("")
                        progress_stats_lbl = ui.label("")

                result_banner = ui.card().classes("w-full bg-[#181B22] border border-gray-800 p-4 gap-2")
                result_banner.set_visibility(False)
                with result_banner:
                    with ui.row().classes("w-full items-center justify-between gap-3 flex-wrap"):
                        with ui.row().classes("items-center gap-2.5 min-w-0 flex-1"):
                            result_icon = ui.icon("check_circle", color="positive").classes("text-2xl")
                            with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                result_heading = ui.label("").classes("text-sm font-semibold text-white")
                                result_detail = ui.label("").classes("text-xs text-gray-400 break-all")
                        result_open_btn = ui.button(
                            "Apri cartella",
                            icon="folder_open",
                            on_click=lambda: _notify_open_folder(state["download_dir"]),
                        ).props("unelevated dense color=positive text-color=black")

            # ===============================================================
            # TAB 2: IMPOSTAZIONI AVANZATE
            # ===============================================================
            with ui.tab_panel(tab_settings).classes("p-0 gap-4 flex flex-col"):
                with ui.grid(columns=1).classes("w-full grid-cols-1 md:grid-cols-2 gap-4"):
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

                        with ui.row().classes("w-full gap-2"):
                            ui.number(
                                label="Chunk anti-throttling (MB)",
                                min=0,
                                max=50,
                                step=1,
                            ).bind_value(state, "http_chunk_size_mb").on(
                                "update:model-value", lambda _: _persist_state()
                            ).props("outlined dense dark").classes("flex-1")

                            ui.number(
                                label="Tentativi (retries)",
                                min=1,
                                max=50,
                                step=1,
                            ).bind_value(state, "retries").on(
                                "update:model-value", lambda _: _persist_state()
                            ).props("outlined dense dark").classes("flex-1")

                # Reset / Auto-save footer
                with ui.row().classes("w-full items-center justify-between bg-[#181B22] border border-gray-800 rounded-lg px-4 py-3"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("cloud_done", color="positive").classes("text-lg")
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
                    )

            # ===============================================================
            # TAB 3: CRONOLOGIA
            # ===============================================================
            with ui.tab_panel(tab_history).classes("p-0 gap-3 flex flex-col"):
                with ui.row().classes("w-full items-center justify-between"):
                    ui.label("Download della sessione corrente").classes("text-sm font-semibold text-gray-300")

                    def _clear_history() -> None:
                        DOWNLOAD_HISTORY.clear()
                        _render_history()
                        ui.notify("Cronologia svuotata.", type="info")

                    ui.button("Svuota cronologia", icon="delete_sweep", on_click=_clear_history).props(
                        "outline dense size=sm color=grey-4"
                    )

                ui_refs["history_container"] = ui.column().classes("w-full gap-2")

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
        except Exception as exc:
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

    def _on_progress_callback(payload: dict[str, Any]) -> None:
        with progress_lock:
            progress_state.update(payload)

    def _cancel_download() -> None:
        cancel_event.set()
        cancel_btn.disable()
        ui.notify("Annullamento in corso...", type="warning")

    cancel_btn.on_click(_cancel_download)

    async def start_download() -> None:
        if runtime_state["downloading"]:
            return
        url = (url_input.value or "").strip()
        if not url:
            ui.notify("Incolla prima un URL YouTube.", type="warning")
            return

        _persist_state(add_recent=True)
        settings_obj = _current_settings_obj()

        runtime_state["downloading"] = True
        cancel_event.clear()
        download_btn.disable()
        preview_btn.disable()
        cancel_btn.enable()
        result_banner.set_visibility(False)

        with progress_lock:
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
            info = await asyncio.to_thread(fetch_media_info, url, settings_obj)
            _render_preview(info)
        except Exception:
            pass

        result: DownloadResult = await asyncio.to_thread(
            download_audio,
            url,
            settings_obj,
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
            result_icon.props("name=check_circle color=positive")
            if result.is_playlist:
                result_heading.set_text(f"Playlist completata: {result.title} ({result.total_count} brani)")
            else:
                result_heading.set_text(f"Scaricato: {result.title}")
            detail_path = result.files[0] if len(result.files) == 1 else result.download_dir
            result_detail.set_text(f"Salvato in: {detail_path}")
            result_open_btn.set_visibility(True)
            _record_history(
                title=result.title,
                audio_format=settings_obj.audio_format,
                download_dir=result.download_dir,
                status="success",
                is_playlist=result.is_playlist,
                total_count=result.total_count,
            )
            ui.notify("Download completato!", type="positive")
        elif result.cancelled:
            result_icon.props("name=cancel color=warning")
            result_heading.set_text("Download annullato")
            result_detail.set_text(result.error or "Operazione interrotta dall'utente.")
            result_open_btn.set_visibility(False)
            _record_history(
                title=result.title or url,
                audio_format=settings_obj.audio_format,
                download_dir=result.download_dir,
                status="cancelled",
                error=result.error,
            )
            ui.notify("Download annullato.", type="warning")
        else:
            result_icon.props("name=error color=negative")
            result_heading.set_text("Errore durante il download")
            result_detail.set_text(result.error or "Errore sconosciuto.")
            result_open_btn.set_visibility(False)
            _record_history(
                title=result.title or url,
                audio_format=settings_obj.audio_format,
                download_dir=result.download_dir,
                status="error",
                error=result.error,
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
        dark=True,
        language="it",
        reload=False,
        show=False,
    )
