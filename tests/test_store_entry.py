"""Synthetic Store launch tests; no GUI, real profile, or actual DPAPI required."""

from __future__ import annotations

import json
import wave
from datetime import date
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest
from cryptography.fernet import Fernet

import store_main
from config.protected_preferences import ProtectedPreferences, ProtectedPreferencesStore
from config.runtime_preferences import get_active_protected_preferences
from core.protected_backup import read_portable_archive
from core.protected_profile_backup import restore_to_new_stage
from core.protected_profile_selection import (
    SELECTION_FILE,
    SLOTS_DIRECTORY,
    ProtectedProfileSelection,
)
from core.protected_repository import ProtectedApplicationRepository
from core.protected_state_store import ProtectedStateStore
from core.service import AppService
from core.types import VoiceAnalysisResult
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
        assert not service.automatic_mood_enabled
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


def test_store_voice_policy_preserves_historical_data_and_excludes_scores_from_reports(
    tmp_path: Path,
) -> None:
    paths, protector = _paths(tmp_path), _SyntheticProtector()
    day_one, day_two = date(2026, 3, 2), date(2026, 3, 4)
    legacy_analysis = VoiceAnalysisResult(200, 10, 180, 220, 0.1, [0.2, 0.3, 0.5])
    acoustic_analysis = VoiceAnalysisResult(220, 12, 190, 250, 0.2, None)
    old_scores = {"happy": 0.2, "sad": 0.3, "angry": 0.5}
    with BytesIO() as buffer:
        with wave.open(buffer, "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(16000)
            writer.writeframes(b"\x00\x00" * 24)
        wav = buffer.getvalue()

    def create(service: AppService, _preferences: ProtectedPreferencesStore) -> None:
        assert not service.automatic_mood_enabled
        assert "mood_happy" not in service.to_export_frames()["voz_semanal"].columns
        service.complete_onboarding(first_name="Synthetic")

    assert launch_store(paths, protector, confirm=lambda *_: True, run=create) is (
        LaunchOutcome.COMPLETED
    )

    # Seed a genuine historical record through the existing protected API, which
    # retains its default behavior outside the Store entry.
    selection = ProtectedProfileSelection(paths.registry, protector)
    with selection.open_selected_session() as repository:
        historical = AppService(repository=repository, contacts_path=paths.contacts)
        assert historical.automatic_mood_enabled
        historical.add_voice_record(day_one, legacy_analysis, {"happy": 0.7}, None)

    def verify(service: AppService, _preferences: ProtectedPreferencesStore) -> None:
        assert not service.automatic_mood_enabled
        assert service.get_state()["records"]["voice"][0]["mood_auto"] == old_scores
        service.add_voice_record(day_one, legacy_analysis, None, None)
        audio_reference = service.add_protected_recording(
            target_date=day_two,
            audio_wav=wav,
            analysis=acoustic_analysis,
        )
        state = service.get_state()
        voice = state["records"]["voice"]
        assert voice[0]["mood_auto"] == old_scores
        assert voice[0]["mood_self"] == {"happy": 0.7}
        assert all("mood_auto" not in row for row in voice[1:])
        assert voice[-1]["audio_saved_path"] == audio_reference
        assert isinstance(service.repository, ProtectedApplicationRepository)
        assert service.repository.read_recording(audio_reference) == wav
        assert all("mood_auto" not in row for row in service.list_voice_records())
        assert all(
            "mood_auto" not in row for row in service.list_voice_records(include_sensitive=True)
        )
        assert service.get_daily_summary(day_one)["voice_samples"] == 2
        daily = service.get_daily_summary(day_two)
        assert daily["voice_energy_avg"] == 0.2
        assert not any(key.startswith("voice_mood_") for key in daily)
        weekly = service.get_weekly_voice_summary()
        assert len(weekly) == 1
        assert weekly[0]["samples"] == 3
        assert weekly[0]["pitch_mean_hz"] == pytest.approx((200 + 200 + 220) / 3)
        assert weekly[0]["pitch_std_hz"] == pytest.approx((10 + 10 + 12) / 3)
        assert weekly[0]["pitch_min_hz"] == pytest.approx((180 + 180 + 190) / 3)
        assert weekly[0]["pitch_max_hz"] == pytest.approx((220 + 220 + 250) / 3)
        assert not any(key.startswith("mood_") for key in weekly[0])
        service.save_wellbeing_log(
            log_id=None,
            target_date=day_two.isoformat(),
            mood=4,
            energy=3,
            sleep=4,
            side_effects=None,
            notes=None,
            linked_source="manual",
        )
        frames = service.to_export_frames()
        assert not any(key.startswith("voice_mood_") for key in frames["resumen_diario"].columns)
        assert not any(key.startswith("mood_") for key in frames["voz_semanal"].columns)
        assert frames["bienestar"]["mood"].tolist() == [4]
        assert service.get_state()["records"]["voice"][0]["mood_auto"] == old_scores

    assert launch_store(paths, protector, confirm=lambda *_: True, run=verify) is (
        LaunchOutcome.COMPLETED
    )
    backup = tmp_path / "synthetic.ttbackup"
    password = "synthetic-backup-password"
    selection.backup_selected(selection.review_selected_backup(backup), password, confirmed=True)
    records = json.loads(read_portable_archive(backup, password)["patient_history.json"])["records"]
    assert records["voice"][0]["mood_auto"] == old_scores
    assert all("mood_auto" not in row for row in records["voice"][1:])

    restore_path = tmp_path / "restored"
    restore_protector = _SyntheticProtector()
    restore_to_new_stage(backup, restore_path, password, restore_protector)
    restored = ProtectedApplicationRepository(
        ProtectedStateStore(restore_path / "profile.ttstate", restore_protector)
    )
    restored_voice = restored.load()["records"]["voice"]
    assert restored_voice[0]["mood_auto"] == old_scores
    assert all("mood_auto" not in row for row in restored_voice[1:])
    assert restored.read_recording(restored_voice[-1]["audio_saved_path"]) == wav
