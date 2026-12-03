"""Lightweight audio library scanner, metadata cache, and artwork extractor."""

from __future__ import annotations

import base64
import hashlib
import os
import struct
import threading
from dataclasses import dataclass
from typing import Any

import mutagen

from config import get_music_root, is_path_within_root, resolve_safe_music_path

AUDIO_EXTENSIONS: set[str] = {".mp3", ".m4a", ".opus", ".flac", ".wav", ".ogg"}
_MAX_METADATA_CACHE = 5000
_CACHE_LOCK = threading.Lock()
_METADATA_CACHE: dict[tuple[str, float, int], tuple[str, str, str, float, bool]] = {}


@dataclass
class AudioTrack:
    """Lightweight representation of a local audio file."""

    track_id: str
    path: str
    title: str
    artist: str
    album: str
    duration_sec: float
    duration_str: str
    mtime: float
    ext: str
    has_artwork: bool = False


def make_track_id(path: str) -> str:
    """Generate a deterministic 12-character ID for an audio file path."""
    norm = os.path.normcase(os.path.abspath(path))
    return hashlib.sha1(norm.encode("utf-8", errors="replace")).hexdigest()[:12]


def format_track_duration(seconds: float | int | None) -> str:
    """Format duration in seconds as MM:SS or H:MM:SS."""
    if seconds is None:
        return "00:00"
    try:
        total = max(0, int(round(float(seconds))))
    except (TypeError, ValueError):
        return "00:00"
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _first_tag_text(tags: Any, keys: tuple[str, ...]) -> str:
    """Extract the first non-empty string value from mutagen tags."""
    if not tags:
        return ""
    for key in keys:
        try:
            val = tags.get(key)
        except Exception:
            val = None
        if val is None:
            continue
        # ID3 Frame objects expose .text
        text_attr = getattr(val, "text", None)
        if isinstance(text_attr, list) and text_attr:
            candidate = str(text_attr[0]).strip()
            if candidate:
                return candidate
        if isinstance(val, list) and val:
            candidate = str(val[0]).strip()
            if candidate:
                return candidate
        if isinstance(val, (str, bytes)):
            candidate = val.decode("utf-8", errors="replace").strip() if isinstance(val, bytes) else val.strip()
            if candidate:
                return candidate
    return ""


def _tags_have_artwork(audio: Any) -> bool:
    """Check whether a mutagen file object has embedded cover art without loading full bytes."""
    if audio is None:
        return False
    pictures = getattr(audio, "pictures", None)
    if pictures:
        return True
    tags = getattr(audio, "tags", None)
    if not tags:
        return False
    try:
        for k in tags.keys():
            key_str = str(k)
            if key_str.startswith("APIC") or key_str in ("covr", "metadata_block_picture"):
                return True
    except Exception:
        pass
    return False


def _read_audio_metadata(path: str, mtime: float, size: int) -> tuple[str, str, str, float, bool]:
    """Read lightweight track tags & duration with (path, mtime, size) caching."""
    cache_key = (os.path.normcase(path), mtime, size)
    with _CACHE_LOCK:
        cached = _METADATA_CACHE.get(cache_key)
    if cached is not None:
        return cached

    fallback_title = os.path.splitext(os.path.basename(path))[0]
    title = fallback_title
    artist = ""
    album = ""
    duration_sec = 0.0
    has_artwork = False

    try:
        audio = mutagen.File(path)
        if audio is not None:
            info = getattr(audio, "info", None)
            if info is not None and getattr(info, "length", None):
                duration_sec = float(info.length)
            tags = getattr(audio, "tags", None)
            if tags is not None:
                title = _first_tag_text(tags, ("TIT2", "\xa9nam", "title", "TITLE")) or fallback_title
                artist = _first_tag_text(tags, ("TPE1", "TPE2", "\xa9ART", "artist", "ARTIST"))
                album = _first_tag_text(tags, ("TALB", "\xa9alb", "album", "ALBUM"))
            has_artwork = _tags_have_artwork(audio)
    except Exception:
        pass

    result = (title, artist, album, duration_sec, has_artwork)
    with _CACHE_LOCK:
        if len(_METADATA_CACHE) >= _MAX_METADATA_CACHE:
            _METADATA_CACHE.clear()
        _METADATA_CACHE[cache_key] = result
    return result


def scan_audio_folder(
    folder: str,
    recursive: bool = True,
    allowed_root: str | None = None,
) -> tuple[list[AudioTrack], str | None]:
    """Scan a directory inside allowed_root (default Music) for supported audio files."""
    cleaned = (folder or "").strip()
    if not cleaned:
        return [], "Nessuna cartella selezionata."

    effective_root = allowed_root or get_music_root()
    safe_root, err = resolve_safe_music_path(cleaned, effective_root)
    if err or not safe_root:
        return [], err

    root = safe_root
    try:
        if not os.path.isdir(root):
            return [], f"Cartella non trovata: {root}"
    except OSError as exc:
        return [], f"Impossibile accedere alla cartella: {exc}"

    tracks: list[AudioTrack] = []
    try:
        if recursive:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = sorted(
                    [
                        d
                        for d in dirnames
                        if not d.startswith(".")
                        and not d.startswith("$")
                        and is_path_within_root(os.path.join(dirpath, d), effective_root)
                    ],
                    key=str.casefold,
                )
                for fname in filenames:
                    ext = os.path.splitext(fname)[1].lower()
                    if ext not in AUDIO_EXTENSIONS:
                        continue
                    full_path = os.path.join(dirpath, fname)
                    if not is_path_within_root(full_path, effective_root):
                        continue
                    track = _build_track(full_path, ext)
                    if track is not None:
                        tracks.append(track)
        else:
            for fname in os.listdir(root):
                ext = os.path.splitext(fname)[1].lower()
                if ext not in AUDIO_EXTENSIONS:
                    continue
                full_path = os.path.join(root, fname)
                if os.path.isfile(full_path) and is_path_within_root(full_path, effective_root):
                    track = _build_track(full_path, ext)
                    if track is not None:
                        tracks.append(track)
    except PermissionError:
        return tracks, "Accesso negato ad alcune cartelle."
    except OSError as exc:
        return tracks, f"Errore lettura cartella: {exc}"

    return tracks, None


def _build_track(full_path: str, ext: str) -> AudioTrack | None:
    try:
        st = os.stat(full_path)
    except OSError:
        return None
    title, artist, album, duration_sec, has_artwork = _read_audio_metadata(
        full_path, st.st_mtime, st.st_size
    )
    return AudioTrack(
        track_id=make_track_id(full_path),
        path=full_path,
        title=title,
        artist=artist,
        album=album,
        duration_sec=duration_sec,
        duration_str=format_track_duration(duration_sec),
        mtime=st.st_mtime,
        ext=ext.lstrip(".").upper(),
        has_artwork=has_artwork,
    )


def _parse_flac_picture_block(raw: bytes) -> tuple[bytes, str] | None:
    """Parse a FLAC METADATA_BLOCK_PICTURE byte payload into (image_bytes, mime_type)."""
    try:
        if len(raw) < 32:
            return None
        offset = 4  # skip picture type
        mime_len = struct.unpack(">I", raw[offset : offset + 4])[0]
        offset += 4
        mime = raw[offset : offset + mime_len].decode("ascii", errors="replace") or "image/jpeg"
        offset += mime_len
        desc_len = struct.unpack(">I", raw[offset : offset + 4])[0]
        offset += 4 + desc_len
        offset += 16  # skip width, height, depth, colors
        data_len = struct.unpack(">I", raw[offset : offset + 4])[0]
        offset += 4
        img_bytes = raw[offset : offset + data_len]
        if img_bytes:
            return img_bytes, mime
    except Exception:
        return None
    return None


def extract_track_artwork(path: str) -> tuple[bytes, str] | None:
    """Extract embedded artwork (bytes, mime_type) from an audio file on demand."""
    if not path or not os.path.isfile(path):
        return None
    try:
        audio = mutagen.File(path)
    except Exception:
        return None
    if audio is None:
        return None

    # FLAC / Vorbis picture list
    pictures = getattr(audio, "pictures", None)
    if pictures:
        pic = pictures[0]
        data = getattr(pic, "data", None)
        if data:
            return bytes(data), getattr(pic, "mime", None) or "image/jpeg"

    tags = getattr(audio, "tags", None)
    if not tags:
        return None

    # MP3 ID3 APIC frames
    try:
        for key in tags.keys():
            if str(key).startswith("APIC"):
                frame = tags.get(key)
                data = getattr(frame, "data", None)
                if data:
                    return bytes(data), getattr(frame, "mime", None) or "image/jpeg"
    except Exception:
        pass

    # M4A / MP4 covr atom
    try:
        covr = tags.get("covr")
        if covr and isinstance(covr, list):
            item = covr[0]
            img_format = getattr(item, "imageformat", None)
            mime = "image/png" if img_format == 14 else "image/jpeg"
            return bytes(item), mime
    except Exception:
        pass

    # Ogg / Opus metadata_block_picture
    try:
        mbp = tags.get("metadata_block_picture")
        if mbp and isinstance(mbp, list):
            decoded = base64.b64decode(mbp[0])
            parsed = _parse_flac_picture_block(decoded)
            if parsed:
                return parsed
    except Exception:
        pass

    return None


def sort_tracks(
    tracks: list[AudioTrack],
    sort_by: str = "title",
    descending: bool = False,
) -> list[AudioTrack]:
    """Return a sorted copy of tracks by title, artist, duration, or recency."""
    if sort_by == "artist":
        key_fn = lambda t: (t.artist.casefold() if t.artist else "zzz", t.title.casefold())
    elif sort_by == "duration":
        key_fn = lambda t: (t.duration_sec, t.title.casefold())
    elif sort_by == "recent":
        key_fn = lambda t: (t.mtime, t.title.casefold())
    else:
        key_fn = lambda t: (t.title.casefold(), t.artist.casefold())

    return sorted(tracks, key=key_fn, reverse=descending)


def filter_tracks(
    tracks: list[AudioTrack],
    query: str = "",
    favorites_only: bool = False,
    favorite_ids: set[str] | None = None,
) -> list[AudioTrack]:
    """Filter tracks by search text and optional favorites membership."""
    q = (query or "").strip().casefold()
    fav_set = favorite_ids or set()
    result: list[AudioTrack] = []
    for track in tracks:
        if favorites_only and track.track_id not in fav_set:
            continue
        if q:
            haystack = f"{track.title} {track.artist} {track.album}".casefold()
            if q not in haystack:
                continue
        result.append(track)
    return result
