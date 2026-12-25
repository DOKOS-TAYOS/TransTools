"""Explicit Windows Store candidate entry; never call the legacy launcher.

This is a source entry for a future packaged Windows executable. The actual
MSIX identity, path virtualization, permissions and native behavior still
require package/device acceptance. It is not a Store submission or an installer.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from config.protected_preferences import ProtectedPreferencesStore
from core.active_profile_crypto import WindowsUserKeyProtector
from core.protected_profile_selection import (
    SLOTS_DIRECTORY,
    ProtectedProfileSelection,
    SelectionCondition,
)
from core.protected_startup import ProtectedSessionOutcome, run_bounded_protected_app_session
from utils import DataStoreError

if TYPE_CHECKING:
    from tkinter import Tk

    from core.protected_state_store import ProfileKeyProtector, ProtectedSnapshot
    from core.service import AppService


class LaunchOutcome(StrEnum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"
    SESSION_FAILED = "session-failed"
    ADMIN_FAILED = "admin-failed"


@dataclass(frozen=True)
class StorePaths:
    root: Path
    contacts: Path

    @property
    def registry(self) -> Path:
        return self.root / "registry"

    @property
    def preferences(self) -> Path:
        return self.root / "preferences"


def _require_directory(path: Path) -> None:
    if not path.is_absolute() or ".." in path.parts:
        raise DataStoreError("Invalid Store directory.")
    for ancestor in (*reversed(path.parents), path):
        info = ancestor.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise DataStoreError("Unsafe Store directory.")


def _windows_paths() -> StorePaths:
    if os.name != "nt":
        raise DataStoreError("The Store entry requires Windows.")
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    _require_directory(local)
    # Distinct from legacy output and independent of the installation directory.
    return StorePaths(
        local / "TransToolsStore",
        Path(__file__).parent / "data" / "contacts.json",
    )


def _layout_exists(paths: StorePaths) -> bool:
    _require_directory(paths.root.parent)
    info = paths.contacts.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise DataStoreError("Bundled resources unavailable.")
    try:
        paths.root.lstat()
    except FileNotFoundError:
        return False
    _require_directory(paths.root)
    _require_directory(paths.registry)
    _require_directory(paths.registry / SLOTS_DIRECTORY)
    _require_directory(paths.preferences)
    if {entry.name for entry in paths.root.iterdir()} != {"registry", "preferences"}:
        raise DataStoreError("Unexpected Store directory contents.")
    return True


def _create_layout(paths: StorePaths) -> None:
    # Never patch an incomplete layout or remove uncertain contents. A partial
    # mkdir failure blocks the next entry until explicit administration.
    paths.root.mkdir()
    paths.registry.mkdir()
    (paths.registry / SLOTS_DIRECTORY).mkdir()
    paths.preferences.mkdir()
    if not _layout_exists(paths):
        raise DataStoreError("Store layout unavailable.")


def _single_reviewable_slot(paths: StorePaths) -> UUID:
    # Only an explicit user review (not automatic recovery) can use this.
    slots = list((paths.registry / SLOTS_DIRECTORY).iterdir())
    if len(slots) != 1:
        raise DataStoreError("Multiple or missing slots; administration required.")
    slot = slots[0]
    _require_directory(slot)
    identity = UUID(hex=slot.name)
    if identity.hex != slot.name:
        raise DataStoreError("Invalid protected slot.")
    return identity


def launch_store(
    paths: StorePaths,
    protector: ProfileKeyProtector,
    *,
    confirm: Callable[[str, UUID | None], bool],
    run: Callable[[AppService, ProtectedPreferencesStore], None],
    administer: Callable[
        [ProtectedProfileSelection, ProtectedPreferencesStore], ProtectedSnapshot | None
    ] | None = None,
) -> LaunchOutcome:
    """One bounded launch, no implicit fallback, deletion or retry.

    All callbacks are synchronous. No service starts until the confirmed
    selection is authenticated again under the registry activity lease.
    The initial creation and selection decisions are deliberately distinct.
    """
    session_attempted = False
    administration_attempted = False
    try:
        exists = _layout_exists(paths)
        selection = ProtectedProfileSelection(paths.registry, protector)
        if not exists:
            if not confirm("prepare" if administer is not None else "create", None):
                return LaunchOutcome.CANCELLED
            _create_layout(paths)
            new_confirmed = True
        else:
            new_confirmed = False

        preferences = ProtectedPreferencesStore(paths.preferences)
        # Reject malformed preferences before creating/selecting a profile.
        preferences.load()
        expected_selection: ProtectedSnapshot | None = None
        if administer is not None:
            # Administration owns a separate Tk lifetime, before any AppService
            # or protected session. Explicit open is the only success route.
            administration_attempted = True
            expected_selection = administer(selection, preferences)
            administration_attempted = False
            if expected_selection is None:
                return LaunchOutcome.CANCELLED
            if selection.inspect_selection() is not SelectionCondition.AUTHENTICATED_MARKER:
                return LaunchOutcome.BLOCKED
        else:
            outcome = _prepare_initial_selection(selection, paths, confirm, new_confirmed)
            if outcome is not None:
                return outcome

        session_attempted = True
        outcome = run_bounded_protected_app_session(
            selection,
            lambda service: run(service, preferences),
            contacts_path=paths.contacts,
            preferences_store=preferences,
            expected_selection=expected_selection,
            automatic_mood_enabled=False,
        )
        if outcome is ProtectedSessionOutcome.COMPLETED:
            return LaunchOutcome.COMPLETED
        return LaunchOutcome.SESSION_FAILED
    except BaseException:
        if session_attempted:
            return LaunchOutcome.SESSION_FAILED
        if administration_attempted:
            return LaunchOutcome.ADMIN_FAILED
        return LaunchOutcome.BLOCKED


def _prepare_initial_selection(
    selection: ProtectedProfileSelection, paths: StorePaths,
    confirm: Callable[[str, UUID | None], bool], new_confirmed: bool,
) -> LaunchOutcome | None:
    """Original minimal source-entry path used by synthetic/injected callers."""
    condition = selection.inspect_selection()
    if condition is SelectionCondition.EMPTY_WITHOUT_HISTORY_EVIDENCE:
        if not new_confirmed and not confirm("create", None):
            return LaunchOutcome.CANCELLED
        plan = selection.stage_fresh_initial(uuid4(), confirmed=True)
        if not confirm("select", plan.slot_id):
            return LaunchOutcome.CANCELLED
        selection.select_initial(plan, confirmed=True)
    elif condition is SelectionCondition.HISTORY_AMBIGUOUS:
        # A cancelled first selection may leave a complete stage.
        # Missing history can also represent damage: explicitly review a
        # single slot and never create, assume prior identity or repair.
        slot_id = _single_reviewable_slot(paths)
        plan = selection.review_initial(slot_id)
        if not plan.ready:
            return LaunchOutcome.BLOCKED
        if not confirm("review", plan.slot_id):
            return LaunchOutcome.CANCELLED
        selection.select_initial(plan, confirmed=True)
    elif condition is not SelectionCondition.AUTHENTICATED_MARKER:
        return LaunchOutcome.BLOCKED
    return None


_PROMPTS = {
    "sensitive-data": (
        "TransTools trata localmente los datos personales que elijas aportar, incluidos datos "
        "sensibles de salud y voz. ¿Autorizas expresamente su tratamiento local durante esta "
        "sesión para las funciones que elijas? Puedes usar la administración solo para revisar "
        "o borrar datos existentes, sin añadir nuevos. La grabación y los informes legibles "
        "requieren confirmaciones aparte. Si eliges No, se cerrará sin abrir perfiles. "
        "Esta decisión no se guarda.\n\n"
        "TransTools handles personal data you choose to provide locally, including sensitive "
        "health and voice data. Do you expressly authorize local processing during this session "
        "for the functions you choose? You can use administration only to review or delete "
        "existing data, without adding new data. Recording and readable reports require separate "
        "confirmations. Choose No to close without opening profiles. This choice is not saved."
    ),
    "prepare": (
        "¿Preparar la ubicación local protegida? Después podrás crear un perfil vacío, "
        "restaurar una copia o importar datos anteriores. No se copiará nada automáticamente.\n\n"
        "Prepare protected local storage? You can then create an empty profile, restore a "
        "backup or import legacy data. Nothing is copied automatically."
    ),
    "create": (
        "¿Crear un perfil local protegido nuevo y vacío? No se copiarán datos antiguos.\n\n"
        "Create a new empty protected local profile? Existing data will not be copied."
    ),
    "select": (
        "¿Activar el perfil nuevo que se acaba de preparar?\n\n"
        "Activate the newly prepared profile?"
    ),
    "review": (
        "No se puede determinar el historial de selección. Se ha revisado un único perfil "
        "existente. No se conoce cuál era el perfil anterior. ¿Seleccionar explícitamente "
        "el perfil revisado?\n\nSelection history is uncertain. One existing profile has "
        "been reviewed. Its previous selection is unknown. Explicitly select this profile?"
    ),
}
_BLOCKED = (
    "No se pudo abrir la aplicación protegida. No se iniciará un perfil alternativo. "
    "Conserva los archivos y revisa el estado antes de continuar.\n\n"
    "Protected startup could not complete. No alternative profile will open. "
    "Preserve the files and review the current state before continuing."
)


def _confirm(action: str, slot_id: UUID | None) -> bool:
    from tkinter import messagebox

    prompt = _PROMPTS[action]
    if slot_id is not None:
        prompt += f"\n\nIdentificador / Identifier: {slot_id.hex}"
    return messagebox.askyesno("TransTools", prompt, default=messagebox.NO)


def _run_menu(service: AppService, preferences: ProtectedPreferencesStore) -> None:
    # Import the shared menu only after the protected session is active.
    from frontend.ui_dialogs.protected_preferences_dialog import show_protected_preferences_dialog
    from main import _run_main_menu

    def edit_preferences(menu: Tk) -> None:
        show_protected_preferences_dialog(menu, preferences)

    _run_main_menu(
        service,
        config_callback=edit_preferences,
    )


def _administer(
    selection: ProtectedProfileSelection, preferences: ProtectedPreferencesStore,
) -> ProtectedSnapshot | None:
    from frontend.ui_dialogs.protected_administration_dialog import show_store_administration

    return show_store_administration(selection, preferences)


def main() -> int:
    """Windows-only candidate entry; bounded status without raw diagnostics."""
    try:
        paths = _windows_paths()
        # Real Store entry: ask before reading or preparing the protected layout.
        # Acceptance is for this process only, not a persisted permission.
        if not _confirm("sensitive-data", None):
            return 0
        outcome = launch_store(
            paths,
            WindowsUserKeyProtector(),
            confirm=_confirm,
            run=_run_menu,
            administer=_administer,
        )
    except BaseException:
        outcome = LaunchOutcome.BLOCKED
    if outcome in (LaunchOutcome.SESSION_FAILED, LaunchOutcome.ADMIN_FAILED):
        # Do not open another Tk window or pump callbacks after uncertain cleanup.
        return 1
    if outcome is LaunchOutcome.BLOCKED:
        try:
            from tkinter import messagebox

            messagebox.showerror("TransTools", _BLOCKED)
        except BaseException:
            pass
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
