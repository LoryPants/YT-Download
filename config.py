"""Persistent configuration management for ytFetch."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from typing import Any

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.normpath(os.environ.get("YTFETCH_DATA_DIR", "").strip() or BASE_DIR)
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
COOKIES_PATH = os.path.join(BASE_DIR, "cookies.txt")

AUDIO_FORMATS: dict[str, str] = {
    "mp3": "MP3",
    "m4a": "M4A (AAC)",
    "opus": "Opus",
    "flac": "FLAC (Lossless)",
    "wav": "WAV (Non compresso)",
}

LOSSLESS_FORMATS: set[str] = {"flac", "wav"}
THUMBNAIL_SUPPORTED_FORMATS: set[str] = {"mp3", "m4a", "flac", "opus"}

AUDIO_QUALITIES: dict[str, str] = {
    "128": "128 kbps",
    "192": "192 kbps (Consigliato)",
    "256": "256 kbps",
    "320": "320 kbps (Alta)",
    "0": "Migliore disponibile",
}

FILENAME_TEMPLATES: dict[str, str] = {
    "%(title)s": "Titolo (es. Canzone.mp3)",
    "%(artist,uploader)s - %(title)s": "Artista - Titolo",
    "%(title)s [%(id)s]": "Titolo [ID YouTube]",
}

PLAYER_CLIENTS: dict[str, str] = {
    "android_ios": "Android + iOS (Consigliato)",
    "default": "Predefinito yt-dlp",
    "android": "Solo Android",
    "ios": "Solo iOS",
    "web": "Web",
}


def get_default_download_dir() -> str:
    """Return the default download folder, honoring YTFETCH_DOWNLOAD_DIR if set."""
    env_dir = os.environ.get("YTFETCH_DOWNLOAD_DIR", "").strip()
    if env_dir:
        return os.path.normpath(env_dir)

    return os.path.join(os.path.expanduser("~"), "Music")


@dataclass
class DownloadSettings:
    """User-configurable download and yt-dlp preferences."""

    download_dir: str = field(default_factory=get_default_download_dir)
    recent_dirs: list[str] = field(default_factory=list)
    audio_format: str = "mp3"
    audio_quality: str = "192"
    download_playlist: bool = False
    playlist_subfolder: bool = True
    playlist_max_items: int = 0  # 0 = unlimited
    embed_metadata: bool = True
    embed_thumbnail: bool = True
    crop_thumbnail_square: bool = True
    filename_template: str = "%(title)s"
    skip_existing: bool = True
    restrict_filenames: bool = False
    use_cookies: bool = False
    player_client: str = "android_ios"
    http_chunk_size_mb: int = 5
    retries: int = 15

    def to_dict(self) -> dict[str, Any]:
        """Serialize settings to a JSON-compatible dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> DownloadSettings:
        """Build validated DownloadSettings from an arbitrary dictionary."""
        defaults = cls()
        if not isinstance(data, dict):
            return defaults

        download_dir = str(data.get("download_dir") or "").strip() or defaults.download_dir

        raw_recent = data.get("recent_dirs", [])
        recent_dirs: list[str] = []
        if isinstance(raw_recent, list):
            for item in raw_recent:
                if isinstance(item, str) and item.strip():
                    recent_dirs.append(os.path.normpath(item.strip()))

        audio_format = str(data.get("audio_format", defaults.audio_format)).lower()
        if audio_format not in AUDIO_FORMATS:
            audio_format = defaults.audio_format

        audio_quality = str(data.get("audio_quality", defaults.audio_quality))
        if audio_quality not in AUDIO_QUALITIES:
            audio_quality = defaults.audio_quality

        player_client = str(data.get("player_client", defaults.player_client))
        if player_client not in PLAYER_CLIENTS:
            player_client = defaults.player_client

        filename_template = str(data.get("filename_template") or "").strip() or defaults.filename_template

        def _as_int(key: str, default: int, minimum: int = 0) -> int:
            try:
                val = int(data.get(key, default))
                return max(minimum, val)
            except (TypeError, ValueError):
                return default

        settings = cls(
            download_dir=os.path.normpath(download_dir),
            recent_dirs=[],
            audio_format=audio_format,
            audio_quality=audio_quality,
            download_playlist=bool(data.get("download_playlist", defaults.download_playlist)),
            playlist_subfolder=bool(data.get("playlist_subfolder", defaults.playlist_subfolder)),
            playlist_max_items=_as_int("playlist_max_items", defaults.playlist_max_items, 0),
            embed_metadata=bool(data.get("embed_metadata", defaults.embed_metadata)),
            embed_thumbnail=bool(data.get("embed_thumbnail", defaults.embed_thumbnail)),
            crop_thumbnail_square=bool(data.get("crop_thumbnail_square", defaults.crop_thumbnail_square)),
            filename_template=filename_template,
            skip_existing=bool(data.get("skip_existing", defaults.skip_existing)),
            restrict_filenames=bool(data.get("restrict_filenames", defaults.restrict_filenames)),
            use_cookies=bool(data.get("use_cookies", defaults.use_cookies)),
            player_client=player_client,
            http_chunk_size_mb=_as_int("http_chunk_size_mb", defaults.http_chunk_size_mb, 0),
            retries=_as_int("retries", defaults.retries, 1),
        )

        # Deduplicate recent_dirs while preserving order
        seen: set[str] = set()
        for path in recent_dirs:
            norm_key = os.path.normcase(path)
            if norm_key not in seen:
                seen.add(norm_key)
                settings.recent_dirs.append(path)
                if len(settings.recent_dirs) >= 6:
                    break

        return settings

    def add_recent_dir(self, path: str, max_items: int = 6) -> None:
        """Prepend a directory to recent_dirs, deduplicating case-insensitively on Windows."""
        cleaned = (path or "").strip()
        if not cleaned:
            return
        normalized = os.path.normpath(cleaned)
        target_key = os.path.normcase(normalized)
        filtered = [p for p in self.recent_dirs if os.path.normcase(os.path.normpath(p)) != target_key]
        self.recent_dirs = [normalized, *filtered][:max_items]


def resolve_cookies_path() -> str:
    """Resolve cookies.txt path from env var, DATA_DIR, or project root."""
    env_path = os.environ.get("YTFETCH_COOKIES_PATH", "").strip()
    if env_path:
        return os.path.normpath(env_path)

    data_cookies = os.path.join(DATA_DIR, "cookies.txt")
    try:
        if os.path.isfile(data_cookies):
            return data_cookies
    except OSError:
        pass
    return COOKIES_PATH


def cookies_file_exists() -> bool:
    """Return True if a resolved cookies.txt file exists and is non-empty."""
    path = resolve_cookies_path()
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def load_settings(path: str = CONFIG_PATH) -> DownloadSettings:
    """Load settings from JSON file, creating defaults if missing or invalid."""
    if not os.path.exists(path):
        settings = DownloadSettings()
        settings.add_recent_dir(settings.download_dir)
        save_settings(settings, path)
        return settings

    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        settings = DownloadSettings.from_dict(raw)
    except (OSError, json.JSONDecodeError):
        settings = DownloadSettings()

    if not settings.recent_dirs:
        settings.add_recent_dir(settings.download_dir)
    return settings


def save_settings(settings: DownloadSettings, path: str = CONFIG_PATH) -> None:
    """Persist settings safely to JSON."""
    directory = os.path.dirname(os.path.abspath(path))
    if directory and not os.path.exists(directory):
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(settings.to_dict(), fh, indent=2, ensure_ascii=False)


def reset_settings(path: str = CONFIG_PATH) -> DownloadSettings:
    """Reset settings to factory defaults and persist to disk."""
    settings = DownloadSettings()
    settings.add_recent_dir(settings.download_dir)
    save_settings(settings, path)
    return settings
