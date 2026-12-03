"""Interactive NiceGUI folder browser and path helpers for ytFetch."""

from __future__ import annotations

import os
import string
from typing import Callable

from nicegui import ui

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


def list_subdirectories(path: str) -> tuple[list[str], str | None]:
    """List sorted visible subdirectories in path, handling permission errors gracefully."""
    if not path:
        return [], "Percorso non valido."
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
            if os.path.isdir(full):
                dirs.append(name)
        except OSError:
            continue
    dirs.sort(key=str.casefold)
    return dirs, None


def get_parent_dir(path: str) -> str:
    """Return the parent directory, staying at the filesystem/drive root."""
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


def get_breadcrumbs(path: str) -> list[tuple[str, str]]:
    """Split a path into clickable (label, full_path) breadcrumb segments."""
    if not path:
        return []
    normalized = os.path.normpath(path)
    drive, tail = os.path.splitdrive(normalized)
    crumbs: list[tuple[str, str]] = []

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


def create_subdirectory(parent_path: str, folder_name: str) -> tuple[str | None, str | None]:
    """Validate and create a new subdirectory inside parent_path."""
    cleaned = (folder_name or "").strip()
    if not cleaned:
        return None, "Inserisci un nome per la nuova cartella."
    if cleaned in (".", "..") or any(ch in INVALID_WIN_CHARS for ch in cleaned):
        return None, "Il nome contiene caratteri non validi (< > : \" / \\ | ? *)."

    target = os.path.join(parent_path, cleaned)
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
    ) -> None:
        self.on_select = on_select
        self.recent_dirs = recent_dirs
        self.current_path = self._resolve_start_path(initial_path)

        with ui.dialog() as self.dialog, ui.card().classes(
            "w-[95vw] sm:w-full max-w-2xl max-h-[90vh] bg-[#181B22] border border-gray-700 p-3.5 sm:p-5 gap-2.5"
        ):
            with ui.row().classes("w-full items-center justify-between no-wrap"):
                with ui.row().classes("items-center gap-2 min-w-0"):
                    ui.icon("folder_open", color="primary").classes("text-xl sm:text-2xl shrink-0")
                    ui.label("Cartella di destinazione").classes("text-base sm:text-lg font-semibold text-white truncate")
                ui.button(icon="close", on_click=self.dialog.close).props("flat round size=md color=grey")

            # Drives & Quick Shortcuts
            with ui.row().classes("w-full flex-wrap items-center gap-1.5"):
                for drive in get_windows_drives():
                    ui.button(
                        drive,
                        icon="storage",
                        on_click=lambda d=drive: self._navigate(d),
                    ).props("outline dense size=sm color=grey-4").classes("text-xs")

                for label, icon, shortcut_path in get_quick_shortcuts():
                    ui.button(
                        label,
                        icon=icon,
                        on_click=lambda p=shortcut_path: self._navigate(p),
                    ).props("outline dense size=sm color=primary").classes("text-xs")

            if self.recent_dirs:
                with ui.row().classes("w-full flex-wrap items-center gap-1.5"):
                    ui.label("Recenti:").classes("text-xs text-gray-400 mr-1")
                    for recent in self.recent_dirs[:4]:
                        short_name = os.path.basename(os.path.normpath(recent)) or recent
                        ui.button(
                            short_name,
                            icon="history",
                            on_click=lambda p=recent: self._navigate(p),
                        ).props("flat dense size=sm color=amber").tooltip(recent).classes("text-xs")

            # Path bar + Up button
            with ui.row().classes("w-full items-center gap-2 no-wrap"):
                ui.button(
                    icon="arrow_upward",
                    on_click=lambda: self._navigate(get_parent_dir(self.current_path)),
                ).props("outline dense color=grey-4").tooltip("Cartella superiore")

                self.path_input = (
                    ui.input(value=self.current_path, placeholder="Percorso cartella...")
                    .props("outlined dense dark")
                    .classes("flex-1 text-sm")
                )
                self.path_input.on("keydown.enter", lambda: self._navigate(self.path_input.value))

                ui.button("Vai", on_click=lambda: self._navigate(self.path_input.value)).props("unelevated dense color=secondary")

            # Breadcrumbs
            self.breadcrumbs_row = ui.row().classes("w-full flex-wrap items-center gap-1 text-xs bg-[#0F1117] px-3 py-1.5 rounded")

            # Scrollable folder list
            self.list_container = ui.scroll_area().classes("w-full h-52 sm:h-64 bg-[#0F1117] rounded border border-gray-800 p-2")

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
                ).props("outline dense color=amber").classes("min-h-[40px] px-3 shrink-0")

            # Footer actions
            with ui.row().classes("w-full justify-end gap-2 pt-2 border-t border-gray-800 flex-wrap"):
                ui.button("Annulla", on_click=self.dialog.close).props("flat color=grey-4").classes("min-h-[42px]")
                ui.button(
                    "Seleziona cartella",
                    icon="check",
                    on_click=self._confirm_selection,
                ).props("unelevated color=primary").classes("min-h-[42px] flex-1 sm:flex-initial")

        self._render_view()

    @staticmethod
    def _resolve_start_path(initial_path: str) -> str:
        candidates = [initial_path, os.path.expanduser("~"), get_windows_drives()[0]]
        for candidate in candidates:
            if not candidate:
                continue
            try:
                if os.path.isdir(candidate):
                    return os.path.normpath(candidate)
            except OSError:
                continue
        return os.getcwd()

    def open(self) -> None:
        self.dialog.open()

    def _navigate(self, target_path: str) -> None:
        cleaned = (target_path or "").strip()
        if not cleaned:
            return
        normalized = os.path.normpath(cleaned)
        try:
            is_dir = os.path.isdir(normalized)
        except OSError:
            is_dir = False

        if not is_dir:
            ui.notify(f"Cartella non trovata: {normalized}", type="warning")
            return

        self.current_path = normalized
        self.path_input.value = self.current_path
        self._render_view()

    def _handle_create_folder(self) -> None:
        new_path, err = create_subdirectory(self.current_path, self.new_folder_input.value)
        if err:
            ui.notify(err, type="negative")
            return
        self.new_folder_input.value = ""
        if new_path:
            ui.notify(f"Cartella creata: {os.path.basename(new_path)}", type="positive")
            self._navigate(new_path)

    def _confirm_selection(self) -> None:
        selected = (self.path_input.value or self.current_path).strip()
        if not selected:
            ui.notify("Seleziona una cartella valida.", type="warning")
            return
        normalized = os.path.normpath(selected)
        self.dialog.close()
        self.on_select(normalized)

    def _render_view(self) -> None:
        self.breadcrumbs_row.clear()
        with self.breadcrumbs_row:
            crumbs = get_breadcrumbs(self.current_path)
            for idx, (label, full_path) in enumerate(crumbs):
                if idx > 0:
                    ui.label("/").classes("text-gray-500")
                ui.button(
                    label,
                    on_click=lambda p=full_path: self._navigate(p),
                ).props("flat dense size=sm no-caps color=grey-3").classes("px-1 min-w-0")

        self.list_container.clear()
        dirs, err = list_subdirectories(self.current_path)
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
                                "w-full items-center gap-2 px-3 py-2.5 min-h-[44px] rounded cursor-pointer hover:bg-[#1E232D] transition-colors"
                            )
                            .on("click", lambda _, p=full: self._navigate(p))
                        ):
                            ui.icon("folder", color="amber").classes("text-xl")
                            ui.label(name).classes("text-sm text-gray-200 truncate flex-1")
                            ui.icon("chevron_right", color="grey").classes("text-base")
