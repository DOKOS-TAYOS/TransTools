"""Synthetic Store launch tests; no GUI, real profile, or actual DPAPI required."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest
from cryptography.fernet import Fernet

import store_main
from config.protected_preferences import ProtectedPreferences, ProtectedPreferencesStore
from config.runtime_preferences import get_active_protected_preferences
from core.protected_profile_selection import SELECTION_FILE, SLOTS_DIRECTORY
from core.service import AppService
from store_main import LaunchOutcome, StorePaths, launch_store


class _SyntheticProtector:
    def __init__(self) -> None:
        self.cipher = Fernet(Fernet.generate_key())

    def wrap(self, key: bytes) -> bytes:
        return self.cipher.encrypt(key)

    def unwrap(self, wrapped: bytes) -> bytes:
        return self.cipher.decrypt(wrapped)


def _paths(tmp_path: Path) -> StorePaths:
    return StorePaths(
        tmp_path / "Store",
        Path(__file__).resolve().parents[1] / "src" / "data" / "contacts.json",
    )


def test_confirm_creation_selection_and_protected_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths, protector = _paths(tmp_path), _SyntheticProtector()
    decisions: list[tuple[str, UUID | None]] = []
    observed: list[ProtectedPreferences | None] = []

    def forbid(*args: object, **kwargs: object) -> None:
        pytest.fail("Legacy configuration or service used")

    monkeypatch.setattr("core.context.get_app_service", forbid)
    monkeypatch.setattr("config.env.load_legacy_environment", forbid)
    monkeypatch.setattr("config.env.initialize_and_validate_config", forbid)
    monkeypatch.setattr("utils.setup_logging", forbid)

    def confirm(action: str, slot_id: UUID | None) -> bool:
        decisions.append((action, slot_id))
        assert not (paths.registry / SELECTION_FILE).exists()
        return True

    def run(service: AppService, preferences: ProtectedPreferencesStore) -> None:
        assert service.uses_protected_storage
        assert service.needs_onboarding()
        observed.append(get_active_protected_preferences())
        snapshot = preferences.load()
        preferences.save(snapshot, ProtectedPreferences(language="en"))

    assert launch_store(paths, protector, confirm=confirm, run=run) is LaunchOutcome.COMPLETED
    assert [action for action, _ in decisions] == ["create", "select"]
    assert decisions[0][1] is None
    assert isinstance(decisions[1][1], UUID)
    assert observed == [ProtectedPreferences()]
    assert get_active_protected_preferences() is None

    def run_again(service: AppService, preferences: ProtectedPreferencesStore) -> None:
        assert service.uses_protected_storage
        assert get_active_protected_preferences() == ProtectedPreferences(language="en")
        assert preferences.directory == paths.preferences

    assert launch_store(
        paths, protector, confirm=lambda *_: pytest.fail("Unexpected consent"), run=run_again,
    ) is LaunchOutcome.COMPLETED
    assert get_active_protected_preferences() is None


def test_cancel_before_any_layout_creation(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    assert launch_store(
        paths, _SyntheticProtector(), confirm=lambda *_: False,
        run=lambda *_: pytest.fail("Unexpected service"),
    ) is LaunchOutcome.CANCELLED
    assert not paths.root.exists()


def test_cancel_selection_and_review_existing_slot(tmp_path: Path) -> None:
    paths, protector = _paths(tmp_path), _SyntheticProtector()
    assert launch_store(
        paths, protector, confirm=lambda action, _: action == "create",
        run=lambda *_: pytest.fail("Unexpected service"),
    ) is LaunchOutcome.CANCELLED
    assert not (paths.registry / SELECTION_FILE).exists()
    slots = list((paths.registry / SLOTS_DIRECTORY).iterdir())
    assert len(slots) == 1
    reviewed: list[tuple[str, UUID | None]] = []

    def confirm(action: str, slot_id: UUID | None) -> bool:
        reviewed.append((action, slot_id))
        return True

    assert launch_store(
        paths, protector, confirm=confirm, run=lambda *_: None,
    ) is LaunchOutcome.COMPLETED
    assert reviewed == [("review", UUID(hex=slots[0].name))]


def test_partial_layout_is_blocked_without_repair(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.root.mkdir()
    assert launch_store(
        paths, _SyntheticProtector(), confirm=lambda *_: pytest.fail("Unexpected consent"),
        run=lambda *_: pytest.fail("Unexpected service"),
    ) is LaunchOutcome.BLOCKED
    assert list(paths.root.iterdir()) == []


def test_missing_selector_with_prior_lock_is_not_guessed(tmp_path: Path) -> None:
    paths, protector = _paths(tmp_path), _SyntheticProtector()
    assert launch_store(
        paths, protector, confirm=lambda *_: True, run=lambda *_: None,
    ) is LaunchOutcome.COMPLETED
    (paths.registry / SELECTION_FILE).unlink()
    assert launch_store(
        paths, protector, confirm=lambda *_: pytest.fail("Unexpected consent"),
        run=lambda *_: pytest.fail("Unexpected service"),
    ) is LaunchOutcome.BLOCKED
    assert not (paths.registry / SELECTION_FILE).exists()


def test_error_in_session_is_terminal_and_bounded(tmp_path: Path) -> None:
    paths, protector = _paths(tmp_path), _SyntheticProtector()

    def run(*_: object) -> None:
        raise RuntimeError("private synthetic detail")

    assert launch_store(
        paths, protector, confirm=lambda *_: True, run=run,
    ) is LaunchOutcome.SESSION_FAILED
    assert get_active_protected_preferences() is None


@pytest.mark.parametrize("existing", [False, True])
def test_main_declined_sensitive_data_does_not_enter_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, existing: bool,
) -> None:
    paths = _paths(tmp_path)
    marker = paths.root / "untouched"
    if existing:
        paths.root.mkdir()
        marker.write_bytes(b"synthetic existing data")

    calls: list[tuple[str, UUID | None]] = []

    def decline(action: str, slot: UUID | None) -> bool:
        calls.append((action, slot))
        return False

    def unexpected(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Declined privacy consent must not open protected storage.")

    monkeypatch.setattr(store_main, "_windows_paths", lambda: paths)
    monkeypatch.setattr(store_main, "_confirm", decline)
    monkeypatch.setattr(store_main, "WindowsUserKeyProtector", unexpected)
    monkeypatch.setattr(store_main, "launch_store", unexpected)
    monkeypatch.setattr("tkinter.messagebox.showerror", unexpected)

    assert store_main.main() == 0
    assert calls == [("sensitive-data", None)]
    if existing:
        assert list(paths.root.iterdir()) == [marker]
        assert marker.read_bytes() == b"synthetic existing data"
    else:
        assert not paths.root.exists()


def test_sensitive_data_prompt_defaults_to_no(monkeypatch: pytest.MonkeyPatch) -> None:
    from tkinter import messagebox

    def decline(title: str, message: str, *, default: str) -> bool:
        assert title == "TransTools"
        assert default == messagebox.NO
        assert "salud y voz" in message and "health and voice" in message
        assert "borrar datos existentes" in message and "delete existing data" in message
        assert "Esta decisión no se guarda" in message and "This choice is not saved" in message
        return False

    monkeypatch.setattr(messagebox, "askyesno", decline)
    assert store_main._confirm("sensitive-data", None) is False


def test_main_accepts_sensitive_data_before_administration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    calls: list[str] = []
    protector = _SyntheticProtector()

    def accept(action: str, slot: UUID | None) -> bool:
        assert action == "sensitive-data" and slot is None
        calls.append("consent")
        return True

    def make_protector() -> _SyntheticProtector:
        calls.append("protector")
        return protector

    def launch(
        actual_paths: StorePaths, actual_protector: object, **callbacks: object,
    ) -> LaunchOutcome:
        assert actual_paths == paths
        assert actual_protector is protector
        assert callbacks["administer"] is store_main._administer
        assert callbacks["confirm"] is accept
        assert callbacks["run"] is store_main._run_menu
        calls.append("launch")
        return LaunchOutcome.CANCELLED

    monkeypatch.setattr(store_main, "_windows_paths", lambda: paths)
    monkeypatch.setattr(store_main, "_confirm", accept)
    monkeypatch.setattr(store_main, "WindowsUserKeyProtector", make_protector)
    monkeypatch.setattr(store_main, "launch_store", launch)
    assert store_main.main() == 0
    assert calls == ["consent", "protector", "launch"]
    assert not paths.root.exists()


def test_main_does_not_open_another_tk_dialog_after_session_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(store_main, "_windows_paths", lambda: _paths(tmp_path))
    consent = Mock(return_value=True)
    failed_launch = Mock(return_value=LaunchOutcome.SESSION_FAILED)
    unexpected_dialog = Mock()
    monkeypatch.setattr(store_main, "_confirm", consent)
    monkeypatch.setattr(store_main, "launch_store", failed_launch)
    monkeypatch.setattr("tkinter.messagebox.showerror", unexpected_dialog)
    assert store_main.main() == 1
    consent.assert_called_once_with("sensitive-data", None)
    failed_launch.assert_called_once()
    unexpected_dialog.assert_not_called()


def test_malformed_preferences_block_before_session(tmp_path: Path) -> None:
    paths, protector = _paths(tmp_path), _SyntheticProtector()
    assert launch_store(
        paths, protector, confirm=lambda *_: True, run=lambda *_: None,
    ) is LaunchOutcome.COMPLETED
    store = ProtectedPreferencesStore(paths.preferences)
    store.path.write_text("invalid", encoding="utf-8")
    assert launch_store(
        paths, protector, confirm=lambda *_: pytest.fail("Unexpected consent"),
        run=lambda *_: pytest.fail("Unexpected service"),
    ) is LaunchOutcome.BLOCKED


def test_menu_uses_protected_specific_preferences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths, protector = _paths(tmp_path), _SyntheticProtector()
    called: list[ProtectedPreferencesStore] = []

    def preferences_dialog(menu: object, store: ProtectedPreferencesStore) -> bool:
        assert menu == "synthetic menu"
        called.append(store)
        return True

    def menu(service: AppService, *, config_callback) -> None:
        assert service.uses_protected_storage
        assert get_active_protected_preferences() is not None
        config_callback("synthetic menu")

    monkeypatch.setattr("main._run_main_menu", menu)
    monkeypatch.setattr(
        "frontend.ui_dialogs.protected_preferences_dialog.show_protected_preferences_dialog",
        preferences_dialog,
    )
    assert launch_store(
        paths, protector, confirm=lambda *_: True, run=store_main._run_menu,
    ) is LaunchOutcome.COMPLETED
    assert len(called) == 1
    assert called[0].directory == paths.preferences
