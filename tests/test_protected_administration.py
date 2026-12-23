"""Synthetic Store administration across active, absent and retired selections."""

from __future__ import annotations

import json
import wave
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

import store_main
from config.protected_preferences import ProtectedPreferencesStore
from config.runtime_preferences import get_active_protected_preferences
from core.protected_administration import ImportKind, ProtectedAdministration
from core.protected_backup import make_portable_archive
from core.protected_profile_backup import snapshot_completed_stage
from core.protected_profile_selection import (
    ACTIVITY_LOCK,
    SELECTION_FILE,
    SLOTS_DIRECTORY,
    ProtectedProfileSelection,
    SelectionCondition,
)
from core.protected_state_store import ProtectedSnapshot
from core.repository import default_history_state, default_profile_state
from core.service import AppService
from store_main import LaunchOutcome, StorePaths, launch_store
from utils import DataStoreError

_PASSWORD = "synthetic-password"


class _Protector:
    def __init__(self) -> None:
        self.cipher = Fernet(Fernet.generate_key())

    def wrap(self, key: bytes) -> bytes:
        return self.cipher.encrypt(key)

    def unwrap(self, wrapped: bytes) -> bytes:
        return self.cipher.decrypt(wrapped)


def _registry(root: Path) -> ProtectedProfileSelection:
    (root / SLOTS_DIRECTORY).mkdir(parents=True)
    return ProtectedProfileSelection(root, _Protector())


def _contents() -> dict[str, bytes]:
    return {
        "patient_profile.json": json.dumps(default_profile_state()).encode(),
        "patient_history.json": json.dumps(default_history_state()).encode(),
        ".voice_metrics.key": Fernet.generate_key(),
    }


def _archive(path: Path) -> dict[str, bytes]:
    contents = _contents()
    path.write_bytes(make_portable_archive(contents, _PASSWORD))
    return contents


def test_restore_to_pristine_registry_does_not_create_dummy_or_select(tmp_path: Path) -> None:
    registry = _registry(tmp_path / "registry")
    admin = ProtectedAdministration(registry)
    archive = tmp_path / "portable.ttbackup"
    contents = _archive(archive)
    target = uuid4()
    plan = admin.review_import(ImportKind.ARCHIVE, archive, target, _PASSWORD)
    assert registry.inspect_selection() is SelectionCondition.EMPTY_WITHOUT_HISTORY_EVIDENCE
    assert not (registry.root / ACTIVITY_LOCK).exists()
    assert admin.slots() == ()
    with pytest.raises(DataStoreError):
        admin.stage_import(plan, _PASSWORD, confirmed=False)
    assert admin.slots() == ()
    with pytest.raises(DataStoreError):
        admin.stage_import(plan, "wrong-synthetic-password", confirmed=True)
    assert not (registry.root / ACTIVITY_LOCK).exists()
    staged = admin.stage_import(plan, _PASSWORD, confirmed=True)
    assert staged.slot_id == target and staged.ready
    assert admin.slots() == (target,)
    assert not (registry.root / SELECTION_FILE).exists()
    assert snapshot_completed_stage(registry._stage(target)) == contents
    review = admin.review_selection(target)
    with pytest.raises(DataStoreError):
        admin.select(review, confirmed=False)
    admin.select(review, confirmed=True)
    assert admin.selected_slot() == target


def test_blank_switch_delete_and_restore_after_retirement(tmp_path: Path) -> None:
    registry = _registry(tmp_path / "registry")
    admin = ProtectedAdministration(registry)
    first, second = uuid4(), uuid4()
    admin.stage_blank(admin.review_blank(), first, confirmed=True)
    admin.select(admin.review_selection(first), confirmed=True)
    admin.stage_blank(admin.review_blank(), second, confirmed=True)
    assert admin.selected_slot() == first
    admin.select(admin.review_selection(second), confirmed=True)
    registry.delete_inactive_slot(registry.review_inactive_deletion(first), confirmed=True)
    registry.delete_selected_slot(registry.review_selected_deletion(), confirmed=True)
    assert registry.inspect_selection() is SelectionCondition.RETIRED_SELECTION_ABSENT
    assert admin.slots() == ()
    marker = (registry.root / SELECTION_FILE).read_bytes()
    archive = tmp_path / "portable.ttbackup"
    contents = _archive(archive)
    restored = uuid4()
    plan = admin.review_import(ImportKind.ARCHIVE, archive, restored, _PASSWORD)
    admin.stage_import(plan, _PASSWORD, confirmed=True)
    assert (registry.root / SELECTION_FILE).read_bytes() == marker
    assert admin.selected_slot() is None
    admin.select(admin.review_selection(restored), confirmed=True)
    assert admin.selected_slot() == restored
    assert snapshot_completed_stage(registry._stage(restored)) == contents


def test_legacy_migration_and_audio_mapping_preserve_source(tmp_path: Path) -> None:
    registry = _registry(tmp_path / "registry")
    admin = ProtectedAdministration(registry)
    legacy = tmp_path / "legacy"
    audio = legacy / "audio"
    audio.mkdir(parents=True)
    old = _contents()
    history = json.loads(old["patient_history.json"])
    history["records"]["voice"].append({"audio_saved_path": str(audio / "voice.wav")})
    old["patient_history.json"] = json.dumps(history).encode()
    stream = BytesIO()
    with wave.open(stream, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(b"\x00\x00\x01\x00" * 250)
    old["audio/voice.wav"] = stream.getvalue()
    for name, data in old.items():
        (legacy / name).write_bytes(data)
    target = uuid4()
    review = admin.review_import(ImportKind.LEGACY, legacy, target)
    assert review.unresolved == 1
    staged = admin.stage_import(review, confirmed=True)
    assert not staged.ready
    with pytest.raises(DataStoreError):
        admin.review_selection(target)
    mapping = admin.review_mapping(target, legacy)
    assert len(mapping.mapping.mappings) == 1
    with pytest.raises(DataStoreError):
        admin.map_legacy_audio(mapping, confirmed=False)
    assert admin.map_legacy_audio(mapping, confirmed=True).ready
    assert not (registry.root / SELECTION_FILE).exists()
    admin.select(admin.review_selection(target), confirmed=True)
    assert admin.selected_slot() == target
    assert all((legacy / name).read_bytes() == data for name, data in old.items())
    migrated = snapshot_completed_stage(registry._stage(target))
    assert json.loads(migrated["patient_history.json"])["records"]["voice"][0][
        "audio_saved_path"
    ] == "ttaudio:audio/voice.wav"
    with pytest.raises(DataStoreError):
        admin.review_mapping(target, legacy)


def test_stale_legacy_review_and_active_lease_block_mutations(tmp_path: Path) -> None:
    registry = _registry(tmp_path / "registry")
    admin = ProtectedAdministration(registry)
    first = uuid4()
    admin.stage_blank(admin.review_blank(), first, confirmed=True)
    admin.select(admin.review_selection(first), confirmed=True)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    contents = _contents()
    for name, data in contents.items():
        (legacy / name).write_bytes(data)
    target = uuid4()
    plan = admin.review_import(ImportKind.LEGACY, legacy, target)
    profile = legacy / "patient_profile.json"
    profile.write_bytes(contents["patient_profile.json"] + b"\n")
    with pytest.raises(DataStoreError):
        admin.stage_import(plan, confirmed=True)
    assert admin.slots() == (first,)
    new_plan = admin.review_import(ImportKind.LEGACY, legacy, target)
    with registry.open_selected_session():
        with pytest.raises(DataStoreError):
            admin.stage_import(new_plan, confirmed=True)
    assert admin.slots() == (first,)


def test_explicit_missing_selector_recovery(tmp_path: Path) -> None:
    registry = _registry(tmp_path / "registry")
    admin = ProtectedAdministration(registry)
    target = uuid4()
    admin.stage_blank(admin.review_blank(), target, confirmed=True)
    admin.select(admin.review_selection(target), confirmed=True)
    (registry.root / SELECTION_FILE).unlink()
    review = admin.review_selection(target)
    assert review.condition is SelectionCondition.MISSING_WITH_LOCK
    assert not (registry.root / SELECTION_FILE).exists()
    admin.select(review, confirmed=True)
    assert admin.selected_slot() == target


def _paths(tmp_path: Path) -> StorePaths:
    return StorePaths(
        tmp_path / "Store",
        Path(__file__).resolve().parents[1] / "src" / "data" / "contacts.json",
    )


def test_launch_admin_runs_before_service_and_explicit_open(tmp_path: Path) -> None:
    paths, protector = _paths(tmp_path), _Protector()
    events: list[str] = []

    def confirm(action: str, _: object) -> bool:
        assert action == "prepare"
        events.append("prepare")
        return True

    def administer(
        registry: ProtectedProfileSelection, _: ProtectedPreferencesStore,
    ) -> ProtectedSnapshot:
        assert get_active_protected_preferences() is None
        admin = ProtectedAdministration(registry)
        slot = uuid4()
        admin.stage_blank(admin.review_blank(), slot, confirmed=True)
        admin.select(admin.review_selection(slot), confirmed=True)
        events.append("admin-closed")
        return admin.review_open(slot)

    def run(service: AppService, _: ProtectedPreferencesStore) -> None:
        assert service.uses_protected_storage
        assert get_active_protected_preferences() is not None
        events.append("active")

    assert launch_store(
        paths, protector, confirm=confirm, run=run, administer=administer,
    ) is LaunchOutcome.COMPLETED
    assert events == ["prepare", "admin-closed", "active"]
    assert get_active_protected_preferences() is None
    assert launch_store(
        paths, protector, confirm=lambda *_: pytest.fail("Unexpected setup"),
        run=lambda *_: pytest.fail("Unexpected open"), administer=lambda *_: None,
    ) is LaunchOutcome.CANCELLED


def test_open_plan_cannot_silently_switch_after_admin_closes(tmp_path: Path) -> None:
    paths = _paths(tmp_path)

    def administer(
        registry: ProtectedProfileSelection, _: ProtectedPreferencesStore,
    ) -> ProtectedSnapshot:
        admin = ProtectedAdministration(registry)
        first, second = uuid4(), uuid4()
        admin.stage_blank(admin.review_blank(), first, confirmed=True)
        admin.select(admin.review_selection(first), confirmed=True)
        admin.stage_blank(admin.review_blank(), second, confirmed=True)
        reviewed_open = admin.review_open(first)
        admin.select(admin.review_selection(second), confirmed=True)
        return reviewed_open

    assert launch_store(
        paths, _Protector(), confirm=lambda *_: True,
        run=lambda *_: pytest.fail("Unexpected service"), administer=administer,
    ) is LaunchOutcome.SESSION_FAILED


def test_failed_admin_is_terminal_without_new_tk_dialog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _paths(tmp_path)

    def fail(*_: object) -> None:
        raise RuntimeError("synthetic private detail")

    assert launch_store(
        paths, _Protector(), confirm=lambda *_: True,
        run=lambda *_: pytest.fail("Unexpected service"), administer=fail,
    ) is LaunchOutcome.ADMIN_FAILED
    monkeypatch.setattr(store_main, "_windows_paths", lambda: paths)
    consent = Mock(return_value=True)
    failed_launch = Mock(return_value=LaunchOutcome.ADMIN_FAILED)
    unexpected_dialog = Mock()
    monkeypatch.setattr(store_main, "_confirm", consent)
    monkeypatch.setattr(store_main, "launch_store", failed_launch)
    monkeypatch.setattr("tkinter.messagebox.showerror", unexpected_dialog)
    assert store_main.main() == 1
    consent.assert_called_once_with("sensitive-data", None)
    failed_launch.assert_called_once()
    unexpected_dialog.assert_not_called()


def test_selected_orphan_recovery_is_explicit_and_never_invents_history(tmp_path: Path) -> None:
    registry = _registry(tmp_path / "registry")
    admin = ProtectedAdministration(registry)
    slot = uuid4()
    admin.stage_blank(admin.review_blank(), slot, confirmed=True)
    admin.select(admin.review_selection(slot), confirmed=True)
    original_selector = (registry.root / SELECTION_FILE).read_bytes()
    stage = registry._stage(slot)
    snapshot = stage.load()
    stream = BytesIO()
    with wave.open(stream, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(b"\x00\x00\x01\x00" * 250)
    orphan = uuid4()
    stage.write_audio(orphan, stream.getvalue(), expected_revision=snapshot.revision)
    with pytest.raises(DataStoreError):
        admin.review_open(slot)
    plan = admin.review_orphans(slot)
    assert len(plan.recovery.recovered) == 1
    with pytest.raises(DataStoreError):
        admin.recover_orphans(plan, confirmed=False)
    assert admin.recover_orphans(plan, confirmed=True) == 1
    assert stage.load().state["documents"] == snapshot.state["documents"]
    assert admin.review_orphans(slot).recovery.recovered == ()
    assert (registry.root / SELECTION_FILE).read_bytes() == original_selector
    assert admin.review_open(slot) is not None
