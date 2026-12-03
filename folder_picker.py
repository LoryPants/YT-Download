"""Interactive NiceGUI folder browser and path helpers for ytFetch."""

from __future__ import annotations

import os
import string
from typing import Callable

from nicegui import ui

from config import get_music_root, is_path_within_root, resolve_safe_music_path

INVALID_WIN_CHARS = set('<>:"/\\|?*')


def get_windows_drives() -> list[str]:
    """Return available drive roots on Windows, or ['/'] on POSIX systems."""
    if os.name != "nt":
        return ["/"]
    drives: list[str] = []
    for letter in string.ascii_uppercase:
        root = f"{letter}:\\"
        try:
            if os.path.exists(root):
                drives.append(root)
        except OSError:
            continue
    return drives or ["C:\\"]


def get_quick_shortcuts() -> list[tuple[str, str, str]]:
    """Return existing quick-access folder shortcuts as (label, icon, path)."""
    home = os.path.expanduser("~")
    candidates: list[tuple[str, str, str]] = []
    env_dir = os.environ.get("YTFETCH_DOWNLOAD_DIR", "").strip()
    if env_dir:
        candidates.append(("Downloads", "library_music", env_dir))
    candidates.extend(
        [
            ("Musica", "library_music", os.path.join(home, "Music")),
            ("Download", "download", os.path.join(home, "Downloads")),
            ("Desktop", "desktop_windows", os.path.join(home, "Desktop")),
            ("Home", "home", home),
        ]
    )
    available: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for label, icon, path in candidates:
        try:
            if os.path.isdir(path):
                norm = os.path.normpath(path)
                key = os.path.normcase(norm)
                if key not in seen:
                    seen.add(key)
                    available.append((label, icon, norm))
        except OSError:
            continue
    return available


def list_subdirectories(path: str, root_dir: str | None = None) -> tuple[list[str], str | None]:
    """List sorted visible subdirectories in path, enforcing root_dir confinement if provided."""
    if not path:
        return [], "Percorso non valido."
    if root_dir and not is_path_within_root(path, root_dir):
        return [], "Accesso consentito solo alla cartella Musica e sottocartelle."
    try:
        entries = os.listdir(path)
    except PermissionError:
        return [], "Accesso negato a questa cartella."
    except FileNotFoundError:
        return [], "La cartella non esiste."
    except OSError as exc:
        return [], f"Impossibile leggere la cartella: {exc}"

    dirs: list[str] = []
    for name in entries:
        if name.startswith(".") or name.startswith("$"):
            continue
        full = os.path.join(path, name)
        try:
            if os.path.isdir(full) and (not root_dir or is_path_within_root(full, root_dir)):
                dirs.append(name)
        except OSError:
            continue
    dirs.sort(key=str.casefold)
    return dirs, None


def get_parent_dir(path: str, root_dir: str | None = None) -> str:
    """Return the parent directory, clamping at root_dir (or filesystem root)."""
    if root_dir:
        real_root = os.path.realpath(os.path.abspath(os.path.normpath(root_dir)))
        if not path or not is_path_within_root(path, real_root):
            return real_root
        real_path = os.path.realpath(os.path.abspath(os.path.normpath(path)))
        if os.path.normcase(real_path) == os.path.normcase(real_root):
            return real_root
        parent = os.path.dirname(real_path)
        return parent if is_path_within_root(parent, real_root) else real_root

    if not path:
        return os.path.expanduser("~")
    normalized = os.path.normpath(path)
    drive, tail = os.path.splitdrive(normalized)
    if drive and (tail in ("", "\\", "/")):
        return f"{drive}\\"
    parent = os.path.dirname(normalized)
    if not parent:
        return normalized
    if drive and parent == drive:
        return f"{drive}\\"
    return parent


def get_breadcrumbs(path: str, root_dir: str | None = None) -> list[tuple[str, str]]:
    """Split a path into clickable (label, full_path) breadcrumb segments."""
    if not path:
        return []

    if root_dir:
        real_root = os.path.realpath(os.path.abspath(os.path.normpath(root_dir)))
        real_path = os.path.realpath(os.path.abspath(os.path.normpath(path)))
        if not is_path_within_root(real_path, real_root):
            return [(os.path.basename(real_root) or "Musica", real_root)]
        crumbs: list[tuple[str, str]] = [(os.path.basename(real_root) or "Musica", real_root)]
        rel = os.path.relpath(real_path, real_root)
        if rel in (".", ""):
            return crumbs
        current = real_root
        for part in rel.split(os.sep):
            if part and part != ".":
                current = os.path.join(current, part)
                crumbs.append((part, current))
        return crumbs

    normalized = os.path.normpath(path)
    drive, tail = os.path.splitdrive(normalized)
    crumbs = []

    if drive:
        root = f"{drive}\\"
        crumbs.append((root, root))
        current = root
        parts = [p for p in tail.strip("\\/").split(os.sep) if p]
    elif normalized.startswith("/"):
        crumbs.append(("/", "/"))
        current = "/"
        parts = [p for p in normalized.strip("/").split("/") if p]
    else:
        current = ""
        parts = [p for p in normalized.split(os.sep) if p]

    for part in parts:
        current = os.path.join(current, part) if current else part
        crumbs.append((part, current))
    return crumbs


def create_subdirectory(
    parent_path: str,
    folder_name: str,
    root_dir: str | None = None,
) -> tuple[str | None, str | None]:
    """Validate and create a new subdirectory inside parent_path (confined to root_dir)."""
    if root_dir:
        safe_parent, err = resolve_safe_music_path(parent_path, root_dir)
        if err or not safe_parent:
            return None, err
        parent_path = safe_parent

    cleaned = (folder_name or "").strip()
    if not cleaned:
        return None, "Inserisci un nome per la nuova cartella."
    if cleaned in (".", "..") or any(ch in INVALID_WIN_CHARS for ch in cleaned):
        return None, "Il nome contiene caratteri non validi (< > : \" / \\ | ? *)."

    target = os.path.join(parent_path, cleaned)
    if root_dir and not is_path_within_root(target, root_dir):
        return None, "Accesso consentito solo alla cartella Musica e sottocartelle."
    try:
        os.makedirs(target, exist_ok=True)
        return os.path.normpath(target), None
    except PermissionError:
        return None, "Permessi insufficienti per creare la cartella qui."
    except OSError as exc:
        return None, f"Errore durante la creazione della cartella: {exc}"


class FolderPickerDialog:
    """Interactive NiceGUI modal dialog for browsing and creating download folders."""

    def __init__(
        self,
        initial_path: str,
        recent_dirs: list[str],
        on_select: Callable[[str], None],
        root_dir: str | None = None,
    ) -> None:
        self.on_select = on_select
        self.root_dir = os.path.realpath(os.path.abspath(os.path.normpath(root_dir or get_music_root())))
        try:
            os.makedirs(self.root_dir, exist_ok=True)
        except OSError:
            pass
        self.recent_dirs = [d for d in recent_dirs if is_path_within_root(d, self.root_dir)]
        self.current_path = self._resolve_start_path(initial_path, self.root_dir)

        with ui.dialog() as self.dialog, ui.card().classes(
            "w-[95vw] sm:w-full max-w-2xl max-h-[90vh] bg-[#0E1015] border border-[#2C3344] shadow-2xl shadow-black/80 p-3.5 sm:p-5 gap-2.5"
        ):
            with ui.row().classes("w-full items-center justify-between no-wrap"):
                with ui.row().classes("items-center gap-2 min-w-0"):
                    ui.icon("folder_open", color="primary").classes("text-xl sm:text-2xl shrink-0")
                    ui.label("Cartella di destinazione (Musica)").classes("text-base sm:text-lg font-semibold text-white truncate")
                ui.button(icon="close", on_click=self.dialog.close).props("flat round size=md color=grey")

            # Confined Shortcuts: Music root + recent subfolders inside Music
            with ui.row().classes("w-full flex-wrap items-center gap-1.5"):
                ui.button(
                    "Musica",
                    icon="library_music",
                    on_click=lambda: self._navigate(self.root_dir),
                ).props("unelevated dense no-caps size=sm").classes("ytf-btn-action text-xs px-2.5")

                for recent in self.recent_dirs[:4]:
                    short_name = os.path.basename(os.path.normpath(recent)) or recent
                    ui.button(
                        short_name,
                        icon="history",
                        on_click=lambda p=recent: self._navigate(p),
                    ).props("unelevated dense no-caps size=sm").tooltip(recent).classes("ytf-chip text-xs px-2.5")

            # Path bar + Up button
            with ui.row().classes("w-full items-center gap-2 no-wrap"):
                ui.button(
                    icon="arrow_upward",
                    on_click=lambda: self._navigate(get_parent_dir(self.current_path, self.root_dir)),
                ).props("unelevated dense").classes("ytf-btn-action min-h-[38px] px-2.5").tooltip("Cartella superiore")

                self.path_input = (
                    ui.input(value=self.current_path, placeholder="Percorso cartella...")
                    .props("outlined dense dark")
                    .classes("flex-1 text-sm")
                )
                self.path_input.on("keydown.enter", lambda: self._navigate(self.path_input.value))

                ui.button("Vai", on_click=lambda: self._navigate(self.path_input.value)).props("unelevated dense no-caps").classes(
                    "ytf-btn-action min-h-[38px] px-3"
                )

            # Breadcrumbs
            self.breadcrumbs_row = ui.row().classes("w-full flex-wrap items-center gap-1 text-xs bg-[#07080B] border border-[#232734] px-3 py-1.5 rounded")

            # Scrollable folder list
            self.list_container = ui.scroll_area().classes("w-full h-52 sm:h-64 bg-[#07080B] rounded border border-[#232734] p-2")

            # Inline create subfolder
            with ui.row().classes("w-full items-center gap-2 no-wrap"):
                self.new_folder_input = (
                    ui.input(placeholder="Nuova sottocartella...")
                    .props("outlined dense dark")
                    .classes("flex-1 text-sm")
                )
                self.new_folder_input.on("keydown.enter", self._handle_create_folder)
                ui.button(
                    "Crea",
                    icon="create_new_folder",
                    on_click=self._handle_create_folder,
                ).props("unelevated dense no-caps").classes("ytf-btn-amber min-h-[40px] px-3 shrink-0")

            # Footer actions
            with ui.row().classes("w-full justify-end gap-2 pt-2 border-t border-[#232734] flex-wrap"):
                ui.button("Annulla", on_click=self.dialog.close).props("unelevated no-caps").classes("ytf-btn-action min-h-[42px] px-4")
                ui.button(
                    "Seleziona cartella",
                    icon="check",
                    on_click=self._confirm_selection,
                ).props("unelevated no-caps color=primary").classes("ytf-btn-primary min-h-[42px] px-4 flex-1 sm:flex-initial")

        self._render_view()

    @staticmethod
    def _resolve_start_path(initial_path: str, root_dir: str) -> str:
        if initial_path and is_path_within_root(initial_path, root_dir):
            try:
                if os.path.isdir(initial_path):
                    return os.path.realpath(os.path.abspath(os.path.normpath(initial_path)))
            except OSError:
                pass
        return root_dir

    def open(self) -> None:
        self.dialog.open()

    def _navigate(self, target_path: str) -> None:
        cleaned = (target_path or "").strip()
        if not cleaned:
            return
        safe_path, err = resolve_safe_music_path(cleaned, self.root_dir)
        if err or not safe_path:
            ui.notify(err or "Percorso fuori dalla cartella Musica.", type="warning")
            return
        try:
            is_dir = os.path.isdir(safe_path)
        except OSError:
            is_dir = False

        if not is_dir:
            ui.notify(f"Cartella non trovata: {safe_path}", type="warning")
            return

        self.current_path = safe_path
        self.path_input.value = self.current_path
        self._render_view()

    def _handle_create_folder(self) -> None:
        new_path, err = create_subdirectory(self.current_path, self.new_folder_input.value, self.root_dir)
        if err:
            ui.notify(err, type="negative")
            return
        self.new_folder_input.value = ""
        if new_path:
            ui.notify(f"Cartella creata: {os.path.basename(new_path)}", type="positive")
            self._navigate(new_path)

    def _confirm_selection(self) -> None:
        selected = (self.path_input.value or self.current_path).strip()
        safe_path, err = resolve_safe_music_path(selected, self.root_dir)
        if err or not safe_path:
            ui.notify(err or "Seleziona una cartella valida dentro Musica.", type="warning")
            return
        self.dialog.close()
        self.on_select(safe_path)

    def _render_view(self) -> None:
        self.breadcrumbs_row.clear()
        with self.breadcrumbs_row:
            crumbs = get_breadcrumbs(self.current_path, self.root_dir)
            for idx, (label, full_path) in enumerate(crumbs):
                if idx > 0:
                    ui.label("/").classes("text-gray-500")
                ui.button(
                    label,
                    on_click=lambda p=full_path: self._navigate(p),
                ).props("flat dense size=sm no-caps color=grey-3").classes("px-1 min-w-0")

        self.list_container.clear()
        dirs, err = list_subdirectories(self.current_path, self.root_dir)
        with self.list_container:
            if err:
                with ui.column().classes("w-full items-center justify-center py-10 text-center gap-2"):
                    ui.icon("lock", color="warning").classes("text-3xl")
                    ui.label(err).classes("text-sm text-amber-400")
            elif not dirs:
                with ui.column().classes("w-full items-center justify-center py-10 text-center gap-2"):
                    ui.icon("folder_off", color="grey").classes("text-3xl")
                    ui.label("Nessuna sottocartella presente.").classes("text-sm text-gray-400")
            else:
                with ui.column().classes("w-full gap-1"):
                    for name in dirs:
                        full = os.path.join(self.current_path, name)
                        with (
                            ui.row()
                            .classes(
                                "w-full items-center gap-2 px-3 py-2.5 min-h-[44px] rounded cursor-pointer border border-transparent hover:bg-[#161B26] hover:border-[#2C3344] transition-colors"
                            )
                            .on("click", lambda _, p=full: self._navigate(p))
                        ):
                            ui.icon("folder", color="amber").classes("text-xl")
                            ui.label(name).classes("text-sm text-gray-200 truncate flex-1")
                            ui.icon("chevron_right", color="grey").classes("text-base")
