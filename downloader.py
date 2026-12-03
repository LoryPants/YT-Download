"""yt-dlp download and media-inspection engine for ytFetch."""

from __future__ import annotations

import os
import tempfile
import threading
import zipfile
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import yt_dlp

from config import (
    LOSSLESS_FORMATS,
    THUMBNAIL_SUPPORTED_FORMATS,
    DownloadSettings,
    resolve_cookies_path,
)


class DownloadCancelled(Exception):
    """Raised inside yt-dlp hooks when the user cancels a download."""


@dataclass
class DownloadResult:
    """Outcome of a single or playlist audio download."""

    success: bool
    title: str
    files: list[str] = field(default_factory=list)
    download_dir: str = ""
    is_playlist: bool = False
    total_count: int = 0
    error: str | None = None
    cancelled: bool = False


def format_duration(seconds: int | float | None) -> str:
    """Format seconds into MM:SS or H:MM:SS."""
    if seconds is None:
        return "--"
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return "--"
    if total < 0:
        return "--"
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def url_has_playlist_param(url: str) -> bool:
    """Return True when a YouTube URL references a playlist or mix."""
    if not url:
        return False
    parsed = urlparse(url.strip())
    query = parse_qs(parsed.query)
    if query.get("list"):
        return True
    return "/playlist" in (parsed.path or "").lower()


def get_extractor_args(player_client: str) -> dict[str, Any] | None:
    """Map UI player_client choice to yt-dlp YouTube extractor_args."""
    mapping = {
        "android_ios": {"youtube": {"player_client": ["android", "ios"]}},
        "android": {"youtube": {"player_client": ["android"]}},
        "ios": {"youtube": {"player_client": ["ios"]}},
        "web": {"youtube": {"player_client": ["web"]}},
    }
    return mapping.get(player_client)


def build_ydl_opts(
    settings: DownloadSettings,
    is_playlist: bool = False,
    progress_hook: Callable[[dict[str, Any]], None] | None = None,
    postprocessor_hook: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Construct yt-dlp options dictionary from DownloadSettings."""
    audio_format = settings.audio_format if settings.audio_format else "mp3"
    extract_audio: dict[str, Any] = {
        "key": "FFmpegExtractAudio",
        "preferredcodec": audio_format,
    }
    if audio_format not in LOSSLESS_FORMATS:
        extract_audio["preferredquality"] = settings.audio_quality

    postprocessors: list[dict[str, Any]] = [extract_audio]

    if settings.embed_metadata:
        postprocessors.append(
            {
                "key": "FFmpegMetadata",
                "add_metadata": True,
            }
        )

    attach_thumb = settings.embed_thumbnail and audio_format in THUMBNAIL_SUPPORTED_FORMATS
    if attach_thumb:
        postprocessors.append(
            {
                "key": "FFmpegThumbnailsConvertor",
                "format": "jpg",
            }
        )
        postprocessors.append(
            {
                "key": "EmbedThumbnail",
                "already_have_thumbnail": False,
            }
        )

    template = (settings.filename_template or "").strip() or "%(title)s"
    if settings.download_playlist and is_playlist and settings.playlist_subfolder:
        outtmpl = os.path.join(
            settings.download_dir,
            "%(playlist_title,Playlist)s",
            f"%(playlist_index)02d - {template}.%(ext)s",
        )
    else:
        outtmpl = os.path.join(settings.download_dir, f"{template}.%(ext)s")

    ydl_opts: dict[str, Any] = {
        "format": "bestaudio/best",
        "outtmpl": outtmpl,
        "postprocessors": postprocessors,
        "noplaylist": not settings.download_playlist,
        "nooverwrites": settings.skip_existing,
        "restrictfilenames": settings.restrict_filenames,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 20,
        "retries": settings.retries,
        "fragment_retries": settings.retries,
        "file_access_retries": 5,
    }

    if attach_thumb:
        ydl_opts["writethumbnail"] = True
        if settings.crop_thumbnail_square:
            ydl_opts["postprocessor_args"] = {
                "ThumbnailsConvertor": [
                    "-vf",
                    "crop='if(gt(ih,iw),iw,ih)':'if(gt(iw,ih),ih,iw)'",
                ]
            }

    if settings.download_playlist:
        ydl_opts["ignoreerrors"] = True
        if settings.playlist_max_items > 0:
            ydl_opts["playlistend"] = int(settings.playlist_max_items)

    if settings.http_chunk_size_mb > 0:
        ydl_opts["http_chunk_size"] = int(settings.http_chunk_size_mb) * 1024 * 1024

    cookies_path = resolve_cookies_path()
    if settings.use_cookies and os.path.exists(cookies_path):
        ydl_opts["cookiefile"] = cookies_path

    extractor_args = get_extractor_args(settings.player_client)
    if extractor_args:
        ydl_opts["extractor_args"] = extractor_args

    if progress_hook is not None:
        ydl_opts["progress_hooks"] = [progress_hook]
    if postprocessor_hook is not None:
        ydl_opts["postprocessor_hooks"] = [postprocessor_hook]

    return ydl_opts


def _pick_thumbnail(info_dict: dict[str, Any]) -> str:
    """Extract best available thumbnail URL from a yt-dlp info dictionary."""
    thumb = info_dict.get("thumbnail")
    if isinstance(thumb, str) and thumb:
        return thumb
    thumbnails = info_dict.get("thumbnails")
    if isinstance(thumbnails, list) and thumbnails:
        for item in reversed(thumbnails):
            if isinstance(item, dict) and item.get("url"):
                return str(item["url"])
    return ""


def fetch_media_info(url: str, settings: DownloadSettings) -> dict[str, Any]:
    """Fetch metadata for a single video or playlist without downloading audio."""
    probe_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": not settings.download_playlist,
        "socket_timeout": 20,
    }
    if settings.download_playlist:
        probe_opts["extract_flat"] = "in_playlist"
        if settings.playlist_max_items > 0:
            probe_opts["playlistend"] = int(settings.playlist_max_items)

    cookies_path = resolve_cookies_path()
    if settings.use_cookies and os.path.exists(cookies_path):
        probe_opts["cookiefile"] = cookies_path

    extractor_args = get_extractor_args(settings.player_client)
    if extractor_args:
        probe_opts["extractor_args"] = extractor_args

    with yt_dlp.YoutubeDL(probe_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if not info:
        raise ValueError("Impossibile recuperare le informazioni dal link fornito.")

    raw_entries = info.get("entries")
    is_playlist = isinstance(raw_entries, list)
    entries: list[dict[str, Any]] = []
    thumbnail = _pick_thumbnail(info)

    if is_playlist:
        for idx, entry in enumerate(raw_entries, start=1):
            if not isinstance(entry, dict):
                continue
            if not thumbnail:
                thumbnail = _pick_thumbnail(entry)
            entries.append(
                {
                    "index": idx,
                    "title": entry.get("title") or f"Brano {idx}",
                    "duration_str": format_duration(entry.get("duration")),
                    "uploader": entry.get("uploader") or entry.get("channel") or "",
                }
            )
            if len(entries) >= 50:
                break
        total_entries = len(raw_entries)
    else:
        total_entries = 1

    return {
        "title": info.get("title") or "Titolo sconosciuto",
        "uploader": info.get("uploader") or info.get("channel") or info.get("playlist_uploader") or "",
        "thumbnail": thumbnail,
        "duration_str": format_duration(info.get("duration")),
        "is_playlist": is_playlist,
        "entry_count": total_entries,
        "entries": entries,
        "has_playlist_param": url_has_playlist_param(url),
    }


def _format_speed(speed_bps: float | int | None) -> str:
    if not speed_bps:
        return "--"
    kb = float(speed_bps) / 1024.0
    if kb < 1024:
        return f"{kb:.0f} KB/s"
    return f"{kb / 1024.0:.2f} MB/s"


def _format_eta(eta_seconds: float | int | None) -> str:
    if eta_seconds is None:
        return "--"
    try:
        secs = max(0, int(eta_seconds))
    except (TypeError, ValueError):
        return "--"
    mins, rem = divmod(secs, 60)
    return f"{mins:02d}:{rem:02d}"


def download_audio(
    url: str,
    settings: DownloadSettings,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> DownloadResult:
    """Download single track or playlist audio according to settings."""
    try:
        os.makedirs(settings.download_dir, exist_ok=True)
    except OSError as exc:
        return DownloadResult(
            success=False,
            title="",
            download_dir=settings.download_dir,
            error=f"Impossibile creare la cartella di destinazione: {exc}",
        )

    is_playlist = False
    detected_title = ""
    detected_total = 1

    if settings.download_playlist:
        try:
            probe = fetch_media_info(url, settings)
            is_playlist = bool(probe.get("is_playlist"))
            detected_title = str(probe.get("title") or "")
            detected_total = int(probe.get("entry_count") or 1)
        except Exception:
            is_playlist = False

    completed_files: list[str] = []
    seen_files: set[str] = set()
    state = {
        "track_index": 1,
        "track_total": detected_total if is_playlist else 1,
        "current_title": detected_title or "Preparazione download...",
    }

    def _emit(payload: dict[str, Any]) -> None:
        if on_progress is not None:
            on_progress(payload)

    def _check_cancel() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelled("Download annullato dall'utente.")

    def _progress_hook(d: dict[str, Any]) -> None:
        _check_cancel()
        info = d.get("info_dict") or {}
        if info.get("title"):
            state["current_title"] = str(info["title"])
        if info.get("playlist_index"):
            state["track_index"] = int(info["playlist_index"])
        if info.get("n_entries"):
            state["track_total"] = int(info["n_entries"])

        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            ratio = min(1.0, max(0.0, float(downloaded) / float(total))) if total > 0 else 0.0
            percent_str = f"{ratio * 100:.1f}%" if total > 0 else (d.get("_percent_str") or "0.0%").strip()
            _emit(
                {
                    "phase": "downloading",
                    "percent": ratio,
                    "percent_str": percent_str,
                    "speed_str": _format_speed(d.get("speed")),
                    "eta_str": _format_eta(d.get("eta")),
                    "current_title": state["current_title"],
                    "track_index": state["track_index"],
                    "track_total": state["track_total"],
                    "postprocessor_name": "",
                }
            )
        elif status == "finished":
            _emit(
                {
                    "phase": "processing",
                    "percent": 1.0,
                    "percent_str": "100%",
                    "speed_str": "--",
                    "eta_str": "00:00",
                    "current_title": state["current_title"],
                    "track_index": state["track_index"],
                    "track_total": state["track_total"],
                    "postprocessor_name": "Conversione audio",
                }
            )

    def _postprocessor_hook(d: dict[str, Any]) -> None:
        _check_cancel()
        info = d.get("info_dict") or {}
        if info.get("title"):
            state["current_title"] = str(info["title"])

        pp_name = str(d.get("postprocessor") or "")
        status = d.get("status")
        if status == "started":
            _emit(
                {
                    "phase": "processing",
                    "percent": 1.0,
                    "percent_str": "100%",
                    "speed_str": "--",
                    "eta_str": "--",
                    "current_title": state["current_title"],
                    "track_index": state["track_index"],
                    "track_total": state["track_total"],
                    "postprocessor_name": pp_name or "Post-elaborazione",
                }
            )
        elif status == "finished":
            filepath = info.get("filepath")
            if isinstance(filepath, str) and filepath and os.path.exists(filepath):
                norm_key = os.path.normcase(os.path.abspath(filepath))
                if norm_key not in seen_files:
                    seen_files.add(norm_key)
                    completed_files.append(filepath)

    ydl_opts = build_ydl_opts(
        settings=settings,
        is_playlist=is_playlist,
        progress_hook=_progress_hook,
        postprocessor_hook=_postprocessor_hook,
    )

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info_dict = ydl.extract_info(url, download=True)

            # Fallback for tracks skipped due to nooverwrites
            if isinstance(info_dict, dict):
                entries = info_dict.get("entries")
                if is_playlist and isinstance(entries, list):
                    for entry in entries:
                        if not isinstance(entry, dict):
                            continue
                        try:
                            prepared = ydl.prepare_filename(entry)
                        except Exception:
                            continue
                        base, _ = os.path.splitext(prepared)
                        candidate = f"{base}.{settings.audio_format}"
                        if os.path.exists(candidate):
                            norm_key = os.path.normcase(os.path.abspath(candidate))
                            if norm_key not in seen_files:
                                seen_files.add(norm_key)
                                completed_files.append(candidate)
                elif not completed_files and not is_playlist:
                    prepared = ydl.prepare_filename(info_dict)
                    base, _ = os.path.splitext(prepared)
                    candidate = f"{base}.{settings.audio_format}"
                    if os.path.exists(candidate):
                        completed_files.append(candidate)

            final_title = (
                (info_dict.get("title") if isinstance(info_dict, dict) else None)
                or detected_title
                or state["current_title"]
            )

        _emit(
            {
                "phase": "finished",
                "percent": 1.0,
                "percent_str": "100%",
                "speed_str": "--",
                "eta_str": "00:00",
                "current_title": final_title,
                "track_index": state["track_index"],
                "track_total": state["track_total"],
                "postprocessor_name": "Completato",
            }
        )

        if not completed_files and not is_playlist:
            return DownloadResult(
                success=False,
                title=final_title,
                files=[],
                download_dir=settings.download_dir,
                is_playlist=is_playlist,
                total_count=state["track_total"],
                error="File audio non trovato al termine della conversione.",
            )

        return DownloadResult(
            success=True,
            title=final_title,
            files=completed_files,
            download_dir=settings.download_dir,
            is_playlist=is_playlist,
            total_count=len(completed_files) if is_playlist else 1,
        )

    except DownloadCancelled:
        return DownloadResult(
            success=False,
            title=detected_title or state["current_title"],
            files=completed_files,
            download_dir=settings.download_dir,
            is_playlist=is_playlist,
            total_count=len(completed_files),
            error="Download annullato dall'utente.",
            cancelled=True,
        )
    except Exception as exc:
        return DownloadResult(
            success=False,
            title=detected_title or state["current_title"],
            files=completed_files,
            download_dir=settings.download_dir,
            is_playlist=is_playlist,
            total_count=len(completed_files),
            error=str(exc),
        )


_INVALID_FILENAME_CHARS = set('<>:"/\\|?*')


def sanitize_download_name(name: str, fallback: str = "ytfetch_audio") -> str:
    """Sanitize a media/playlist title for safe HTTP Content-Disposition filenames."""
    cleaned = "".join(
        "_" if (ch in _INVALID_FILENAME_CHARS or ord(ch) < 32) else ch
        for ch in (name or "").strip()
    )
    cleaned = " ".join(cleaned.split()).strip(" .")
    if not cleaned:
        return fallback
    return cleaned[:120]


def prepare_client_artifact(
    files: list[str],
    title: str,
    temp_dir: str | None = None,
) -> tuple[str, str, str | None]:
    """Return (artifact_path, download_filename, created_temp_dir) for browser delivery.

    Single files are served directly without re-packaging; multiple files (playlists)
    are bundled into an uncompressed ZIP archive inside a temporary directory.
    """
    existing = [os.path.abspath(f) for f in files if isinstance(f, str) and f and os.path.isfile(f)]
    if not existing:
        raise FileNotFoundError("Nessun file audio disponibile per l'invio al dispositivo.")

    if len(existing) == 1:
        single_path = existing[0]
        return single_path, os.path.basename(single_path), None

    created_temp_dir = temp_dir or tempfile.mkdtemp(prefix="ytfetch_zip_")
    os.makedirs(created_temp_dir, exist_ok=True)
    zip_name = f"{sanitize_download_name(title, fallback='ytfetch_playlist')}.zip"
    zip_path = os.path.join(created_temp_dir, zip_name)

    used_names: set[str] = set()
    with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_STORED) as zf:
        for file_path in existing:
            arcname = os.path.basename(file_path)
            stem, ext = os.path.splitext(arcname)
            counter = 1
            while arcname.casefold() in used_names:
                arcname = f"{stem} ({counter}){ext}"
                counter += 1
            used_names.add(arcname.casefold())
            zf.write(file_path, arcname=arcname)

    return zip_path, zip_name, created_temp_dir
