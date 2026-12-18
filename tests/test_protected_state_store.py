"""Exercise the inactive protected state store with synthetic records only."""

from __future__ import annotations

import hashlib
import json
import os
import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from io import BytesIO
from pathlib import Path
from threading import Barrier
from typing import Any
from uuid import UUID, uuid4

import numpy as np
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core import protected_backup, protected_state_store
from core.active_profile_crypto import WindowsUserKeyProtector
from core.legacy_profile_migration import (
    AUDIO_REFERENCE_PREFIX,
    stage_authenticated_snapshot,
    stage_closed_legacy_profile,
)
from core.privacy import VoicePrivacyService
from core.protected_audio_recovery import inspect_orphan_recordings, recover_orphan_recordings
from core.protected_legacy_audio_mapping import (
    apply_legacy_audio_mapping,
    inspect_legacy_audio_mapping,
)
from core.protected_profile_backup import (
    export_completed_stage,
    restore_to_new_stage,
    snapshot_completed_stage,
)
from core.protected_profile_selection import (
    RECOVERY_DIRECTORY,
    SELECTION_FILE,
    SLOTS_DIRECTORY,
    CorruptSelectionRecoveryPlan,
    MissingSelectionRecoveryPlan,
    ProfileReselectionPlan,
    ProtectedProfileSelection,
    SelectionCondition,
)
from core.protected_repository import ProtectedApplicationRepository
from core.protected_startup import ProtectedStartupRoute, prepare_protected_startup
from core.protected_state_store import ProtectedSnapshot, ProtectedStateStore
from core.service import AppService
from core.types import VoiceAnalysisResult
from frontend.ui_dialogs import recording_dialog
from utils import DataStoreError


class TestOnlyProtector:
    """Independent random test wrapping key, never used by the app."""

    __test__ = False

    def __init__(self) -> None:
        self.cipher = AESGCM(AESGCM.generate_key(bit_length=256))

    def wrap(self, key: bytes) -> bytes:
        nonce = os.urandom(12)
        return nonce + self.cipher.encrypt(nonce, key, b"test-only")

    def unwrap(self, wrapped: bytes) -> bytes:
        try:
            return self.cipher.decrypt(wrapped[:12], wrapped[12:], b"test-only")
        except (InvalidTag, ValueError) as exc:
            raise DataStoreError("Synthetic test unwrap rejected.") from exc


def test_create_reload_and_update_ciphertext(tmp_path: Path) -> None:
    path = tmp_path / "profile.ttstate"
    protector = TestOnlyProtector()
    store = ProtectedStateStore(path, protector)
    first = store.create({"profile": {"alias": "synthetic-private-alias"}, "history": []})
    assert b"synthetic-private-alias" not in path.read_bytes()
    copy = ProtectedStateStore(path, protector).load()
    assert copy == first
    second = store.save({"history": ["synthetic-new-record"]}, expected_revision=first.revision)
    assert second.profile_id == first.profile_id
    assert second.revision != first.revision
    assert store.load() == second
    current = path.read_bytes()
    with pytest.raises(DataStoreError):
        store.save({"stale": True}, expected_revision=first.revision)
    assert path.read_bytes() == current
    assert b"synthetic-new-record" not in path.read_bytes()
    assert not list(tmp_path.glob(".tt-state-*.tmp"))


def test_no_implicit_creation_or_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "profile.ttstate"
    store = ProtectedStateStore(path, TestOnlyProtector())
    with pytest.raises(DataStoreError):
        store.load()
    assert not path.exists()
    store.create({"one": 1})
    original = path.read_bytes()
    with pytest.raises(DataStoreError):
        store.create({"overwrite": True})
    assert path.read_bytes() == original


def test_wrong_key_and_corruption_preserve_bytes(tmp_path: Path) -> None:
    path = tmp_path / "profile.ttstate"
    protector = TestOnlyProtector()
    store = ProtectedStateStore(path, protector)
    first = store.create({"sample": 1})
    original = path.read_bytes()
    with pytest.raises(DataStoreError):
        ProtectedStateStore(path, TestOnlyProtector()).load()
    assert path.read_bytes() == original
    for damaged in (original[:-1], original[:-1] + bytes([original[-1] ^ 1]), b"bad"):
        path.write_bytes(damaged)
        with pytest.raises(DataStoreError):
            store.load()
        with pytest.raises(DataStoreError):
            store.save({"sample": 2}, expected_revision=first.revision)
        assert path.read_bytes() == damaged


def test_replace_failure_and_invalid_json_leave_original(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "profile.ttstate"
    store = ProtectedStateStore(path, TestOnlyProtector())
    first = store.create({"sample": 1})
    existing = path.read_bytes()

    def fail(_source, _destination) -> None:
        raise OSError("synthetic replace failure")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(DataStoreError):
        store.save({"sample": 2}, expected_revision=first.revision)
    assert path.read_bytes() == existing
    assert store.load() == first
    assert not list(tmp_path.glob(".tt-state-*.tmp"))
    with pytest.raises(DataStoreError):
        store.save({"invalid": float("nan")}, expected_revision=first.revision)
    assert path.read_bytes() == existing


def test_failed_initial_link_leaves_no_state(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "profile.ttstate"
    store = ProtectedStateStore(path, TestOnlyProtector())

    def fail(_source, _destination) -> None:
        raise OSError("synthetic link failure")

    monkeypatch.setattr(os, "link", fail)
    with pytest.raises(DataStoreError):
        store.create({"sample": 1})
    assert not path.exists()
    assert not list(tmp_path.glob(".tt-state-*.tmp"))


def test_two_writers_same_revision_only_one_commits(tmp_path: Path) -> None:
    path = tmp_path / "profile.ttstate"
    protector = TestOnlyProtector()
    first = ProtectedStateStore(path, protector).create({"value": 0})
    barrier = Barrier(2)

    def update(value: int) -> bool:
        store = ProtectedStateStore(path, protector)
        barrier.wait(timeout=5)
        try:
            store.save({"value": value}, expected_revision=first.revision)
            return True
        except DataStoreError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(update, [1, 2]))
    assert results.count(True) == 1
    assert ProtectedStateStore(path, protector).load().state["value"] in (1, 2)


@pytest.mark.skipif(os.name != "nt", reason="Native current-user DPAPI integration")
def test_windows_dpapi_persisted_state_reopen(tmp_path: Path) -> None:
    path = tmp_path / "profile.ttstate"
    snapshot = ProtectedStateStore(path, WindowsUserKeyProtector()).create({"synthetic": True})
    reopened = ProtectedStateStore(path, WindowsUserKeyProtector())
    assert reopened.load() == snapshot
    updated = reopened.save({"synthetic": False}, expected_revision=snapshot.revision)
    assert ProtectedStateStore(path, WindowsUserKeyProtector()).load() == updated


def _legacy_source(path: Path) -> dict[str, bytes]:
    path.mkdir()
    (path / "audio").mkdir()
    key = Fernet.generate_key()
    token = Fernet(key).encrypt(b'{"synthetic_pitch": 100}').decode("ascii")
    files = {
        "patient_profile.json": b'{ "alias": "synthetic-private-alias" }\n',
        "patient_history.json": json.dumps({"records": {"voice": [
            {"tone_encrypted": token, "audio_saved_path": "synthetic.wav"},
        ]}}).encode(),
        ".voice_metrics.key": key + b"\n",
        "trans_tools_data.json": b'{"synthetic-legacy": {}}\n',
        "audio/synthetic.wav": b"RIFF-synthetic-private-audio-fixture",
    }
    for name, data in files.items():
        (path / name).write_bytes(data)
    return files


def _assert_source(path: Path, expected: dict[str, bytes]) -> None:
    assert {file.relative_to(path).as_posix(): file.read_bytes()
            for file in path.rglob("*") if file.is_file()} == expected


def test_stage_legacy_documents_and_audio_without_source_writes(tmp_path: Path) -> None:
    source, destination = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    snapshot = stage_closed_legacy_profile(source, destination, protector)
    store = ProtectedStateStore(destination / "profile.ttstate", protector)
    assert store.load() == snapshot
    assert snapshot.state["migration_complete"] is True
    assert {name: text.encode("utf-8") for name, text in
            snapshot.state["documents"].items()} == {
        name: data for name, data in expected.items() if not name.startswith("audio/")
    }
    audio = snapshot.state["audio"]["audio/synthetic.wav"]
    identity = UUID(hex=audio["id"])
    assert store.read_audio(identity) == expected["audio/synthetic.wav"]
    assert audio["bytes"] == len(expected["audio/synthetic.wav"])
    for file in destination.rglob("*"):
        if file.is_file():
            ciphertext = file.read_bytes()
            assert b"synthetic-private-" not in ciphertext
            assert expected[".voice_metrics.key"].strip() not in ciphertext
            assert b"synthetic.wav" not in ciphertext
    _assert_source(source, expected)
    with pytest.raises(DataStoreError):
        stage_closed_legacy_profile(source, destination, protector)
    assert store.load() == snapshot


@pytest.mark.parametrize("damage", ["missing-key", "wrong-key", "unknown-audio", "bad-json"])
def test_invalid_legacy_source_creates_no_stage(tmp_path: Path, damage: str) -> None:
    source, destination = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    if damage == "missing-key":
        (source / ".voice_metrics.key").unlink()
        del expected[".voice_metrics.key"]
    elif damage == "wrong-key":
        expected[".voice_metrics.key"] = Fernet.generate_key()
        (source / ".voice_metrics.key").write_bytes(expected[".voice_metrics.key"])
    elif damage == "unknown-audio":
        expected["audio/other.txt"] = b"unexpected"
        (source / "audio/other.txt").write_bytes(expected["audio/other.txt"])
    else:
        expected["patient_profile.json"] = b'{"x": 1, "x": 2}'
        (source / "patient_profile.json").write_bytes(expected["patient_profile.json"])
    with pytest.raises(DataStoreError):
        stage_closed_legacy_profile(source, destination, TestOnlyProtector())
    assert not destination.exists()
    _assert_source(source, expected)


def test_stage_refuses_nested_destination(tmp_path: Path) -> None:
    source = tmp_path / "source"
    expected = _legacy_source(source)
    with pytest.raises(DataStoreError):
        stage_closed_legacy_profile(source, source / "stage", TestOnlyProtector())
    assert not (source / "stage").exists()
    _assert_source(source, expected)


def test_audio_authentication_identity_and_no_overwrite(tmp_path: Path) -> None:
    store = ProtectedStateStore(tmp_path / "profile.ttstate", TestOnlyProtector())
    initial = store.create({"synthetic": True})
    first, second = uuid4(), uuid4()
    store.write_audio(first, b"one", expected_revision=initial.revision)
    store.write_audio(second, b"two", expected_revision=initial.revision)
    with pytest.raises(DataStoreError):
        store.write_audio(first, b"replacement", expected_revision=initial.revision)
    assert store.read_audio(first) == b"one"
    updated = store.save({"synthetic": False}, expected_revision=initial.revision)
    with pytest.raises(DataStoreError):
        store.write_audio(uuid4(), b"stale", expected_revision=initial.revision)
    assert store.load() == updated
    folder = tmp_path / "profile.ttstate.audio"
    path = folder / (first.hex + ".ttaudio")
    original = path.read_bytes()
    path.write_bytes((folder / (second.hex + ".ttaudio")).read_bytes())
    with pytest.raises(DataStoreError):
        store.read_audio(first)
    path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    with pytest.raises(DataStoreError):
        store.read_audio(first)


def test_changed_source_leaves_incomplete_stage(tmp_path: Path, monkeypatch) -> None:
    source, destination = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    write = ProtectedStateStore.write_audio

    def change_source(
        self: ProtectedStateStore, identity: UUID, data: bytes, *, expected_revision: str
    ) -> None:
        write(self, identity, data, expected_revision=expected_revision)
        expected["patient_profile.json"] = b'{"alias":"changed by another writer"}'
        (source / "patient_profile.json").write_bytes(expected["patient_profile.json"])

    monkeypatch.setattr(ProtectedStateStore, "write_audio", change_source)
    with pytest.raises(DataStoreError):
        stage_closed_legacy_profile(source, destination, protector)
    store = ProtectedStateStore(destination / "profile.ttstate", protector)
    assert store.load().state["migration_complete"] is False
    _assert_source(source, expected)


def test_failed_audio_write_preserves_source_and_incomplete_stage(
    tmp_path: Path, monkeypatch
) -> None:
    source, destination = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()

    def fail(_self, _identity, _data, *, expected_revision) -> None:
        raise DataStoreError("Synthetic write failure.")

    monkeypatch.setattr(ProtectedStateStore, "write_audio", fail)
    with pytest.raises(DataStoreError):
        stage_closed_legacy_profile(source, destination, protector)
    assert ProtectedStateStore(destination / "profile.ttstate", protector).load().state[
        "migration_complete"
    ] is False
    _assert_source(source, expected)


@pytest.mark.skipif(os.name != "nt", reason="Native current-user DPAPI integration")
def test_windows_dpapi_migrated_audio_reopen(tmp_path: Path) -> None:
    source, destination = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    snapshot = stage_closed_legacy_profile(source, destination, WindowsUserKeyProtector())
    reopened = ProtectedStateStore(destination / "profile.ttstate", WindowsUserKeyProtector())
    assert reopened.load() == snapshot
    identity = UUID(hex=snapshot.state["audio"]["audio/synthetic.wav"]["id"])
    assert reopened.read_audio(identity) == expected["audio/synthetic.wav"]
    _assert_source(source, expected)


_PORTABLE_PASSWORD = "synthetic-only-recovery-password"


def test_v2_portable_restore_under_independent_key(tmp_path: Path) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    old_protector, new_protector = TestOnlyProtector(), TestOnlyProtector()
    original = stage_closed_legacy_profile(source, stage, old_protector)
    old_store = ProtectedStateStore(stage / "profile.ttstate", old_protector)
    backup = tmp_path / "private.ttbackup"
    export_completed_stage(old_store, backup, _PORTABLE_PASSWORD)
    encrypted = backup.read_bytes()
    assert encrypted.startswith(protected_backup._MAGIC_V2)
    assert b"synthetic-private-" not in encrypted
    assert b"synthetic.wav" not in encrypted
    assert expected[".voice_metrics.key"].strip() not in encrypted
    with pytest.raises(DataStoreError):
        protected_backup.read_archive(backup, _PORTABLE_PASSWORD)
    restored = tmp_path / "restored"
    new = restore_to_new_stage(backup, restored, _PORTABLE_PASSWORD, new_protector)
    new_store = ProtectedStateStore(restored / "profile.ttstate", new_protector)
    assert new.profile_id != original.profile_id
    assert new.state["audio"]["audio/synthetic.wav"]["id"] != (
        original.state["audio"]["audio/synthetic.wav"]["id"]
    )
    assert snapshot_completed_stage(new_store) == expected
    assert snapshot_completed_stage(old_store) == expected
    with pytest.raises(DataStoreError):
        ProtectedStateStore(restored / "profile.ttstate", old_protector).load()
    for path in restored.rglob("*"):
        if path.is_file():
            assert b"synthetic-private-" not in path.read_bytes()
    with pytest.raises(DataStoreError):
        export_completed_stage(old_store, backup, _PORTABLE_PASSWORD)
    with pytest.raises(DataStoreError):
        restore_to_new_stage(backup, restored, _PORTABLE_PASSWORD, new_protector)
    assert backup.read_bytes() == encrypted
    assert new_store.load() == new
    _assert_source(source, expected)


def test_v1_archive_direct_protected_restore(tmp_path: Path) -> None:
    source = tmp_path / "source"
    expected = _legacy_source(source)
    backup = tmp_path / "old.ttbackup"
    backup.write_bytes(protected_backup.make_archive(source, _PORTABLE_PASSWORD))
    destination = tmp_path / "restored"
    protector = TestOnlyProtector()
    restore_to_new_stage(backup, destination, _PORTABLE_PASSWORD, protector)
    # V1 did not include the optional historic single-file JSON.
    del expected["trans_tools_data.json"]
    assert snapshot_completed_stage(
        ProtectedStateStore(destination / "profile.ttstate", protector)
    ) == expected
    assert not (destination / "patient_profile.json").exists()


def test_v2_wrong_password_and_tamper_no_destination(tmp_path: Path) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    backup = tmp_path / "private.ttbackup"
    export_completed_stage(store, backup, _PORTABLE_PASSWORD)
    original = backup.read_bytes()
    destination = tmp_path / "restore"
    with pytest.raises(DataStoreError):
        restore_to_new_stage(backup, destination, "incorrect-password", protector)
    assert not destination.exists()
    for damaged in (
        original[:-1] + bytes([original[-1] ^ 1]),
        protected_backup._MAGIC + original[len(protected_backup._MAGIC):],
        original[:25],
    ):
        backup.write_bytes(damaged)
        with pytest.raises(DataStoreError):
            restore_to_new_stage(backup, destination, _PORTABLE_PASSWORD, protector)
        assert not destination.exists()
    assert snapshot_completed_stage(store) == expected
    _assert_source(source, expected)


@pytest.mark.parametrize("damage", ["incomplete", "orphan", "missing", "corrupt", "catalog"])
def test_unverified_stage_cannot_be_exported(tmp_path: Path, damage: str) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    initial = stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    obj = initial.state["audio"]["audio/synthetic.wav"]
    folder = stage / "profile.ttstate.audio"
    path = folder / (obj["id"] + ".ttaudio")
    if damage == "incomplete":
        initial.state["migration_complete"] = False
        store.save(initial.state, expected_revision=initial.revision)
    elif damage == "orphan":
        store.write_audio(uuid4(), b"orphan", expected_revision=initial.revision)
    elif damage == "missing":
        path.unlink()
    elif damage == "corrupt":
        path.write_bytes(b"corrupt")
    else:
        obj["sha256"] = "0" * 64
        store.save(initial.state, expected_revision=initial.revision)
    backup = tmp_path / "private.ttbackup"
    with pytest.raises(DataStoreError):
        export_completed_stage(store, backup, _PORTABLE_PASSWORD)
    assert not backup.exists()
    _assert_source(source, expected)


def test_v2_publication_failure_no_plaintext_or_overwrite(tmp_path: Path, monkeypatch) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    backup = tmp_path / "private.ttbackup"

    def fail(_source, _destination) -> None:
        raise OSError("synthetic link failure")

    monkeypatch.setattr(os, "link", fail)
    with pytest.raises(DataStoreError):
        export_completed_stage(store, backup, _PORTABLE_PASSWORD)
    assert not backup.exists()
    assert not list(tmp_path.glob(".tt-state-*.tmp"))
    assert snapshot_completed_stage(store) == expected


@pytest.mark.skipif(os.name != "nt", reason="Native current-user DPAPI integration")
def test_windows_dpapi_portable_restore_reopen(tmp_path: Path) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = WindowsUserKeyProtector()
    original = stage_closed_legacy_profile(source, stage, protector)
    backup = tmp_path / "private.ttbackup"
    export_completed_stage(
        ProtectedStateStore(stage / "profile.ttstate", protector), backup, _PORTABLE_PASSWORD
    )
    restored = tmp_path / "restored"
    new = restore_to_new_stage(
        backup, restored, _PORTABLE_PASSWORD, WindowsUserKeyProtector()
    )
    assert new.profile_id != original.profile_id
    assert snapshot_completed_stage(
        ProtectedStateStore(restored / "profile.ttstate", WindowsUserKeyProtector())
    ) == expected


def test_protected_application_service_roundtrip_without_plaintext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)

    def unexpected_key_file(_self: VoicePrivacyService, *_args, **_kwargs) -> None:
        pytest.fail("Protected application must not initialize a plaintext voice key file.")

    monkeypatch.setattr(VoicePrivacyService, "__init__", unexpected_key_file)
    repository = ProtectedApplicationRepository(store)
    service = AppService(repository=repository, contacts_path=tmp_path / "contacts.json")
    service.complete_onboarding("synthetic-new-profile")
    service.add_voice_record(
        date(2026, 1, 1),
        VoiceAnalysisResult(210.0, 10.0, 180.0, 220.0, 0.1, [0.2, 0.3, 0.5]),
        None,
        None,
    )
    reopened = AppService(
        repository=ProtectedApplicationRepository(store), contacts_path=tmp_path / "contacts.json"
    )
    state = reopened.get_state()
    assert state["profile"]["first_name"] == "synthetic-new-profile"
    assert not reopened.needs_onboarding()
    assert reopened.privacy.decrypt_metrics(
        state["records"]["voice"][0]["tone_encrypted"]
    ) == {"synthetic_pitch": 100}
    assert reopened.privacy.decrypt_metrics(
        state["records"]["voice"][1]["tone_encrypted"]
    ) == {
        "pitch_mean_hz": 210.0,
        "pitch_std_hz": 10.0,
        "pitch_min_hz": 180.0,
        "pitch_max_hz": 220.0,
    }
    logical = snapshot_completed_stage(store)
    assert logical[".voice_metrics.key"] == expected[".voice_metrics.key"]
    assert logical["audio/synthetic.wav"] == expected["audio/synthetic.wav"]
    assert json.loads(logical["patient_profile.json"])["alias"] == "synthetic-private-alias"
    assert b"synthetic-new-profile" not in store.path.read_bytes()
    assert not list(stage.rglob("*.json"))
    assert not list(stage.rglob("*.wav"))
    assert not list(stage.rglob(".voice_metrics.key"))
    _assert_source(source, expected)
    backup = tmp_path / "updated.ttbackup"
    export_completed_stage(store, backup, _PORTABLE_PASSWORD)
    destination = tmp_path / "restored"
    other_protector = TestOnlyProtector()
    restore_to_new_stage(backup, destination, _PORTABLE_PASSWORD, other_protector)
    assert snapshot_completed_stage(
        ProtectedStateStore(destination / "profile.ttstate", other_protector)
    ) == logical


def test_protected_application_save_rejects_stale_or_detached_state(tmp_path: Path) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    _legacy_source(source)
    protector = TestOnlyProtector()
    stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    repository = ProtectedApplicationRepository(store)
    stale = repository.load()
    fresh = repository.load()
    foreign = ProtectedApplicationRepository(store).load()
    fresh["profile"]["first_name"] = "synthetic-first-update"
    repository.save(fresh)
    original = store.path.read_bytes()
    for rejected in (stale, fresh, dict(repository.load()), foreign):
        rejected["profile"]["first_name"] = "synthetic-rejected-update"
        with pytest.raises(DataStoreError):
            repository.save(rejected)
        assert store.path.read_bytes() == original
    assert repository.load()["profile"]["first_name"] == "synthetic-first-update"


@pytest.mark.parametrize("operation", ["new", "change", "remove"])
def test_protected_application_rejects_audio_reference_edits(
    tmp_path: Path, operation: str
) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    repository = ProtectedApplicationRepository(store)
    state = repository.load()
    voice = state["records"]["voice"]
    if operation == "new":
        voice.append({"id": "new", "audio_saved_path": "new.wav"})
    elif operation == "change":
        voice[0]["audio_saved_path"] = "other.wav"
    else:
        voice.clear()
    original = store.path.read_bytes()
    with pytest.raises(DataStoreError):
        repository.save(state)
    assert store.path.read_bytes() == original
    assert snapshot_completed_stage(store) == expected
    _assert_source(source, expected)


def test_protected_application_refuses_external_privacy_key(tmp_path: Path) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    _legacy_source(source)
    protector = TestOnlyProtector()
    stage_closed_legacy_profile(source, stage, protector)
    repository = ProtectedApplicationRepository(
        ProtectedStateStore(stage / "profile.ttstate", protector)
    )
    other = VoicePrivacyService(tmp_path / "synthetic-test.key")
    with pytest.raises(DataStoreError):
        AppService(repository=repository, privacy=other)


def _synthetic_wav() -> bytes:
    stream = BytesIO()
    with wave.open(stream, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(b"\x00\x00\x01\x00" * 250)
    return stream.getvalue()


@pytest.mark.parametrize(
    ("save_history", "save_audio"),
    [(False, False), (False, True), (True, False), (True, True)],
)
def test_protected_recording_retention_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, save_history: bool, save_audio: bool
) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    repository = ProtectedApplicationRepository(store)
    service = AppService(repository=repository)
    analysis_calls: list[bool] = []
    synthetic_analysis = VoiceAnalysisResult(
        210.0, 10.0, 180.0, 220.0, 0.1, [0.2, 0.3, 0.5]
    )

    def analyze(_audio, _rate) -> VoiceAnalysisResult:
        analysis_calls.append(True)
        return synthetic_analysis

    def unexpected_plaintext(*_args, **_kwargs) -> str:
        pytest.fail("Protected recording must never initialize the plaintext WAV writer.")

    monkeypatch.setattr(recording_dialog, "analyze_audio", analyze)
    monkeypatch.setattr(recording_dialog, "_save_audio", unexpected_plaintext)
    ref = recording_dialog._process_recorded_audio(
        service, np.zeros(800, dtype=np.float32), 8000, date(2026, 1, 1),
        save_history=save_history, save_audio=save_audio,
    )
    assert analysis_calls == ([True] if save_history else [])
    reopened = ProtectedApplicationRepository(store)
    rows = reopened.load()["records"]["voice"]
    assert len(rows) == (2 if save_history else 1)
    assert rows[0]["audio_saved_path"] == "synthetic.wav"
    assert len(reopened.list_audio_references()) == (2 if save_audio else 1)
    if save_audio:
        assert ref.startswith(AUDIO_REFERENCE_PREFIX)
        wav = reopened.read_recording(ref)
        with wave.open(BytesIO(wav), "rb") as decoded:
            assert decoded.getframerate() == 8000
            assert decoded.getnframes() == 800
        assert all(wav not in item.read_bytes() for item in stage.rglob("*.ttaudio"))
    else:
        assert ref == ""
    if save_history:
        assert rows[-1]["audio_saved_path"] == (ref if save_audio else None)
        assert service.privacy.decrypt_metrics(rows[-1]["tone_encrypted"]) is not None
    else:
        logical = snapshot_completed_stage(store)
        assert logical["patient_profile.json"] == expected["patient_profile.json"]
        assert logical["patient_history.json"] == expected["patient_history.json"]
    assert not list(stage.rglob("*.wav"))
    assert not list(stage.rglob("*.json"))
    _assert_source(source, expected)


def test_protected_recording_references_survive_portable_restore(tmp_path: Path) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    repository = ProtectedApplicationRepository(store)
    service = AppService(repository=repository)
    wav = _synthetic_wav()
    audio_only = service.add_protected_recording(
        target_date=date(2026, 1, 1), audio_wav=wav
    )
    attached = service.add_protected_recording(
        target_date=date(2026, 1, 1), audio_wav=wav,
        analysis=VoiceAnalysisResult(210, 10, 180, 220, 0.1, [0.2, 0.3, 0.5]),
    )
    assert attached != audio_only
    assert service.get_state()["records"]["voice"][-1]["audio_saved_path"] == attached
    backup = tmp_path / "protected.ttbackup"
    export_completed_stage(store, backup, _PORTABLE_PASSWORD)
    restored = tmp_path / "restored"
    other_protector = TestOnlyProtector()
    new = restore_to_new_stage(backup, restored, _PORTABLE_PASSWORD, other_protector)
    assert new.state["audio"] != store.load().state["audio"]
    reopen = ProtectedApplicationRepository(
        ProtectedStateStore(restored / "profile.ttstate", other_protector)
    )
    assert reopen.list_audio_references() == repository.list_audio_references()
    assert reopen.read_recording(audio_only) == reopen.read_recording(attached) == wav
    assert reopen.load()["records"]["voice"][-1]["audio_saved_path"] == attached
    with pytest.raises(DataStoreError):
        reopen.read_recording(str(source / "audio" / "synthetic.wav"))
    with pytest.raises(DataStoreError):
        reopen.read_recording(AUDIO_REFERENCE_PREFIX + "audio/missing.wav")
    _assert_source(source, expected)


@pytest.mark.parametrize("damage", ["bad-wav", "truncated-wav", "oversize", "file-count"])
def test_protected_recording_invalid_input_no_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    from core import protected_repository

    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    repository = ProtectedApplicationRepository(store)
    wav = _synthetic_wav()
    if damage == "bad-wav":
        wav = b"not a wav"
    elif damage == "truncated-wav":
        wav = wav[:-1]
    elif damage == "oversize":
        monkeypatch.setattr(protected_repository, "MAX_PLAINTEXT_BYTES", len(wav) - 1)
    else:
        monkeypatch.setattr(
            protected_repository, "MAX_MANAGED_FILES",
            len(store.load().state["documents"]) + len(store.load().state["audio"]),
        )
    before = store.path.read_bytes()
    with pytest.raises(DataStoreError):
        repository.append_recording(wav)
    assert store.path.read_bytes() == before
    assert snapshot_completed_stage(store) == expected
    _assert_source(source, expected)


@pytest.mark.parametrize("failure", ["before-state-write", "interrupt", "after-state-write"])
def test_protected_recording_transaction_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    repository = ProtectedApplicationRepository(store)
    before = store.path.read_bytes()
    write = protected_state_store._write_ciphertext

    def fail(path: Path, content: bytes, *, create: bool) -> None:
        if path != store.path or create:
            write(path, content, create=create)
            return
        if failure == "interrupt":
            raise KeyboardInterrupt
        if failure == "after-state-write":
            write(path, content, create=create)
        raise DataStoreError("Synthetic failure.")

    monkeypatch.setattr(protected_state_store, "_write_ciphertext", fail)
    with pytest.raises(KeyboardInterrupt if failure == "interrupt" else DataStoreError):
        repository.append_recording(_synthetic_wav())
    if failure == "before-state-write":
        assert store.path.read_bytes() == before
        assert snapshot_completed_stage(store) == expected
        with pytest.raises(DataStoreError):
            repository.load()
        assert len(ProtectedApplicationRepository(store).list_audio_references()) == 1
    elif failure == "interrupt":
        assert store.path.read_bytes() == before
        assert len(list(stage.rglob("*.ttaudio"))) == 2
        with pytest.raises(DataStoreError):
            snapshot_completed_stage(store)
        with pytest.raises(DataStoreError):
            ProtectedApplicationRepository(store)
    else:
        assert store.path.read_bytes() != before
        assert len(ProtectedApplicationRepository(store).list_audio_references()) == 2
    assert not list(stage.rglob("*.wav"))
    _assert_source(source, expected)


@pytest.mark.parametrize("field", ["patient_profile.json", "patient_history.json"])
@pytest.mark.parametrize("version", [2, True, "1"])
def test_protected_application_refuses_unknown_document_schema(
    tmp_path: Path, field: str, version: int | bool | str
) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    _legacy_source(source)
    protector = TestOnlyProtector()
    initial = stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    document = json.loads(initial.state["documents"][field])
    document["schema_version"] = version
    initial.state["documents"][field] = json.dumps(document)
    store.save(initial.state, expected_revision=initial.revision)
    before = store.path.read_bytes()
    with pytest.raises(DataStoreError):
        ProtectedApplicationRepository(store)
    assert store.path.read_bytes() == before


def test_protected_recording_competing_writers(tmp_path: Path, monkeypatch) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    _legacy_source(source)
    protector = TestOnlyProtector()
    stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    repositories = [
        ProtectedApplicationRepository(store), ProtectedApplicationRepository(store)
    ]
    barrier = Barrier(2)
    save = ProtectedStateStore.save_with_audio

    def wait_then_save(self, state, identity, audio, *, expected_revision):
        barrier.wait(timeout=10)
        return save(self, state, identity, audio, expected_revision=expected_revision)

    monkeypatch.setattr(ProtectedStateStore, "save_with_audio", wait_then_save)

    def record(repository: ProtectedApplicationRepository) -> str | None:
        try:
            return repository.append_recording(_synthetic_wav())
        except DataStoreError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(record, repositories))
    assert outcomes.count(None) == 1
    winner = next(ref for ref in outcomes if ref is not None)
    reopened = ProtectedApplicationRepository(store)
    assert len(reopened.list_audio_references()) == 2
    assert reopened.read_recording(winner) == _synthetic_wav()


def test_dangling_logical_audio_reference_fails_closed(tmp_path: Path) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    dangling = json.loads(expected["patient_history.json"])
    dangling["records"]["voice"][0]["audio_saved_path"] = (
        AUDIO_REFERENCE_PREFIX + "audio/missing.wav"
    )
    incomplete = {**expected, "patient_history.json": json.dumps(dangling).encode("utf-8")}
    with pytest.raises(DataStoreError):
        stage_authenticated_snapshot(incomplete, stage, protector)
    assert not stage.exists()
    initial = stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    initial.state["documents"]["patient_history.json"] = json.dumps(dangling)
    store.save(initial.state, expected_revision=initial.revision)
    with pytest.raises(DataStoreError):
        snapshot_completed_stage(store)
    with pytest.raises(DataStoreError):
        ProtectedApplicationRepository(store)
    _assert_source(source, expected)


def test_recover_interrupted_recordings_without_inventing_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    initial = stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    repository = ProtectedApplicationRepository(store)
    original_write = protected_state_store._write_ciphertext

    def interrupt(path: Path, data: bytes, *, create: bool) -> None:
        if path == store.path and not create:
            raise KeyboardInterrupt
        original_write(path, data, create=create)

    with monkeypatch.context() as patch:
        patch.setattr(protected_state_store, "_write_ciphertext", interrupt)
        with pytest.raises(KeyboardInterrupt):
            repository.append_recording(_synthetic_wav())
    before = store.path.read_bytes()
    audio_before = {path.name: path.read_bytes() for path in stage.rglob("*.ttaudio")}
    assert len(audio_before) == 2
    plan = inspect_orphan_recordings(store)
    assert plan.profile_id == initial.profile_id
    assert len(plan.recovered) == 1
    assert store.path.read_bytes() == before
    with pytest.raises(DataStoreError):
        recover_orphan_recordings(store, plan, confirmed=False)
    assert store.path.read_bytes() == before
    refs = recover_orphan_recordings(store, plan, confirmed=True)
    assert len(refs) == 1
    assert refs[0] == plan.recovered[0].reference
    assert audio_before == {path.name: path.read_bytes() for path in stage.rglob("*.ttaudio")}
    reopened = ProtectedApplicationRepository(store)
    assert reopened.read_recording(refs[0]) == _synthetic_wav()
    assert reopened.load()["records"]["voice"][0]["audio_saved_path"] == "synthetic.wav"
    assert len(reopened.load()["records"]["voice"]) == 1
    logical = snapshot_completed_stage(store)
    for name, data in expected.items():
        assert logical[name] == data
    assert logical[plan.recovered[0].logical_name] == _synthetic_wav()
    assert not inspect_orphan_recordings(store).recovered
    with pytest.raises(DataStoreError):
        recover_orphan_recordings(store, plan, confirmed=True)
    assert not list(stage.rglob("*.wav"))
    _assert_source(source, expected)


@pytest.mark.parametrize(
    "damage", ["missing", "corrupt", "bad-orphan", "unknown-entry", "incomplete", "too-many"]
)
def test_orphan_inspection_refuses_unsafe_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    from core import protected_audio_recovery

    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    initial = stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    orphan = uuid4()
    store.write_audio(
        orphan, b"not a wav" if damage == "bad-orphan" else _synthetic_wav(),
        expected_revision=initial.revision,
    )
    folder = stage / "profile.ttstate.audio"
    catalogued = folder / (initial.state["audio"]["audio/synthetic.wav"]["id"] + ".ttaudio")
    if damage == "missing":
        catalogued.unlink()
    elif damage == "corrupt":
        catalogued.write_bytes(b"damaged")
    elif damage == "unknown-entry":
        (folder / "unexpected.tmp").write_bytes(b"synthetic unknown")
    elif damage == "incomplete":
        initial.state["migration_complete"] = False
        store.save(initial.state, expected_revision=initial.revision)
    elif damage == "too-many":
        monkeypatch.setattr(
            protected_audio_recovery, "MAX_MANAGED_FILES", len(initial.state["documents"]) + 1
        )
    before = {p.relative_to(stage): p.read_bytes() for p in stage.rglob("*") if p.is_file()}
    with pytest.raises(DataStoreError):
        inspect_orphan_recordings(store)
    assert before == {
        p.relative_to(stage): p.read_bytes() for p in stage.rglob("*") if p.is_file()
    }
    _assert_source(source, expected)


@pytest.mark.parametrize("change", ["state", "inventory", "tamper"])
def test_orphan_recovery_requires_exact_reviewed_plan(tmp_path: Path, change: str) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    _legacy_source(source)
    protector = TestOnlyProtector()
    initial = stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    orphan = uuid4()
    store.write_audio(orphan, _synthetic_wav(), expected_revision=initial.revision)
    plan = inspect_orphan_recordings(store)
    if change == "state":
        store.save(initial.state, expected_revision=initial.revision)
    elif change == "inventory":
        store.write_audio(uuid4(), _synthetic_wav(), expected_revision=initial.revision)
    else:
        folder = stage / "profile.ttstate.audio"
        (folder / (orphan.hex + ".ttaudio")).write_bytes(b"damaged")
    before = {p.relative_to(stage): p.read_bytes() for p in stage.rglob("*") if p.is_file()}
    with pytest.raises(DataStoreError):
        recover_orphan_recordings(store, plan, confirmed=True)
    assert before == {
        p.relative_to(stage): p.read_bytes() for p in stage.rglob("*") if p.is_file()
    }


def test_orphan_adoption_rechecks_inventory_under_commit_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    _legacy_source(source)
    protector = TestOnlyProtector()
    initial = stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    store.write_audio(uuid4(), _synthetic_wav(), expected_revision=initial.revision)
    plan = inspect_orphan_recordings(store)
    original_save = ProtectedStateStore.save_with_verified_audio_inventory

    def introduce_new_object(self, state, *, expected_revision, expected_inventory):
        self.write_audio(uuid4(), _synthetic_wav(), expected_revision=expected_revision)
        return original_save(
            self, state, expected_revision=expected_revision,
            expected_inventory=expected_inventory,
        )

    monkeypatch.setattr(
        ProtectedStateStore, "save_with_verified_audio_inventory", introduce_new_object
    )
    original = store.path.read_bytes()
    with pytest.raises(DataStoreError):
        recover_orphan_recordings(store, plan, confirmed=True)
    assert store.path.read_bytes() == original
    assert len(inspect_orphan_recordings(store).recovered) == 2


def _mapping_source(path: Path) -> dict[str, bytes]:
    files = _legacy_source(path)
    wav = _synthetic_wav()
    history = json.loads(files["patient_history.json"])
    original = history["records"]["voice"][0]
    audio = path.resolve() / "audio"
    original["audio_saved_path"] = str(audio / "synthetic.wav")
    history["records"]["voice"].extend([
        {"audio_saved_path": str(audio / "synthetic.wav"), "id": "second"},
        {"audio_saved_path": "synthetic.wav", "id": "relative"},
        {"audio_saved_path": str(path.parent / "outside" / "synthetic.wav"), "id": "external"},
        {"audio_saved_path": str(audio / "missing.wav"), "id": "missing"},
        {"audio_saved_path": str(audio / ".." / "audio" / "synthetic.wav"), "id": "traversal"},
        {"audio_saved_path": AUDIO_REFERENCE_PREFIX + "audio/synthetic.wav", "id": "logical"},
        {"audio_saved_path": None, "id": "no-audio"},
        {"audio_saved_path": str(audio / "bad.wav"), "id": "invalid-wav"},
    ])
    files["patient_history.json"] = json.dumps(history).encode("utf-8")
    files["audio/synthetic.wav"] = wav
    files["audio/bad.wav"] = b"invalid synthetic wav"
    for name in ("patient_history.json", "audio/synthetic.wav", "audio/bad.wav"):
        (path / name).write_bytes(files[name])
    return files


def test_verified_legacy_audio_mapping_preserves_source_and_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _mapping_source(source)
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "synthetic.wav").write_bytes(_synthetic_wav())
    protector = TestOnlyProtector()
    initial = stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    before = store.path.read_bytes()
    audio_before = {p.name: p.read_bytes() for p in stage.rglob("*.ttaudio")}
    outside = tmp_path / "outside" / "synthetic.wav"
    original_open = Path.open
    original_stat = Path.stat

    def checked_open(path, *args, **kwargs):
        assert path != outside
        return original_open(path, *args, **kwargs)

    def checked_stat(path, *args, **kwargs):
        assert path != outside
        return original_stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", checked_open)
        patch.setattr(Path, "stat", checked_stat)
        plan = inspect_legacy_audio_mapping(store, source)
    assert plan.profile_id == initial.profile_id
    assert [item.row_index for item in plan.mappings] == [0, 1]
    assert plan.unresolved_count == 5
    assert store.path.read_bytes() == before
    assert str(source) not in repr(plan)
    with pytest.raises(DataStoreError):
        apply_legacy_audio_mapping(store, source, plan, confirmed=False)
    assert store.path.read_bytes() == before
    refs = apply_legacy_audio_mapping(store, source, plan, confirmed=True)
    reference = AUDIO_REFERENCE_PREFIX + "audio/synthetic.wav"
    assert refs == (reference, reference)
    assert audio_before == {p.name: p.read_bytes() for p in stage.rglob("*.ttaudio")}
    after = snapshot_completed_stage(store)
    history = json.loads(expected["patient_history.json"])
    for index in (0, 1):
        history["records"]["voice"][index]["audio_saved_path"] = reference
    assert json.loads(after["patient_history.json"]) == history
    for name, data in expected.items():
        if name != "patient_history.json":
            assert after[name] == data
    reopened = ProtectedApplicationRepository(store)
    assert reopened.read_recording(reference) == _synthetic_wav()
    assert inspect_legacy_audio_mapping(store, source).mappings == ()
    with pytest.raises(DataStoreError):
        apply_legacy_audio_mapping(store, source, plan, confirmed=True)
    assert not list(stage.rglob("*.wav"))
    _assert_source(source, expected)
    backup = tmp_path / "mapped.ttbackup"
    export_completed_stage(store, backup, "synthetic-test-password")
    restored_path = tmp_path / "restored"
    restored_protector = TestOnlyProtector()
    restore_to_new_stage(backup, restored_path, "synthetic-test-password", restored_protector)
    restored = ProtectedStateStore(restored_path / "profile.ttstate", restored_protector)
    assert snapshot_completed_stage(restored) == after
    assert ProtectedApplicationRepository(restored).read_recording(reference) == _synthetic_wav()


@pytest.mark.parametrize(
    "change", ["source-audio", "source-history", "state", "inventory", "damaged"]
)
def test_mapping_refuses_stale_inputs(tmp_path: Path, change: str) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _mapping_source(source)
    protector = TestOnlyProtector()
    initial = stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    plan = inspect_legacy_audio_mapping(store, source)
    if change == "source-audio":
        different = bytearray(expected["audio/synthetic.wav"])
        different[-1] ^= 1
        (source / "audio/synthetic.wav").write_bytes(different)
    elif change == "source-history":
        changed = json.loads(expected["patient_history.json"])
        for row in changed["records"]["voice"][:2]:
            row["audio_saved_path"] = None
        (source / "patient_history.json").write_text(json.dumps(changed), encoding="utf-8")
    elif change == "state":
        store.save(initial.state, expected_revision=initial.revision)
    elif change == "inventory":
        store.write_audio(uuid4(), _synthetic_wav(), expected_revision=initial.revision)
    else:
        folder = stage / "profile.ttstate.audio"
        filename = initial.state["audio"]["audio/synthetic.wav"]["id"] + ".ttaudio"
        (folder / filename).write_bytes(b"damaged")
    before = {p.relative_to(stage): p.read_bytes() for p in stage.rglob("*") if p.is_file()}
    with pytest.raises(DataStoreError):
        apply_legacy_audio_mapping(store, source, plan, confirmed=True)
    assert before == {
        p.relative_to(stage): p.read_bytes() for p in stage.rglob("*") if p.is_file()
    }


def test_mapping_refuses_unrelated_or_unsafe_source(tmp_path: Path) -> None:
    source, other, stage = tmp_path / "source", tmp_path / "other", tmp_path / "stage"
    expected = _mapping_source(source)
    other_expected = _mapping_source(other)
    protector = TestOnlyProtector()
    stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    before = store.path.read_bytes()
    for path in (other, stage, tmp_path / "missing"):
        with pytest.raises(DataStoreError):
            inspect_legacy_audio_mapping(store, path)
        assert store.path.read_bytes() == before
    _assert_source(source, expected)
    _assert_source(other, other_expected)


def test_mapping_rechecks_inventory_under_commit_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, stage = tmp_path / "source", tmp_path / "stage"
    expected = _mapping_source(source)
    protector = TestOnlyProtector()
    stage_closed_legacy_profile(source, stage, protector)
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    plan = inspect_legacy_audio_mapping(store, source)
    original_save = ProtectedStateStore.save_with_verified_audio_inventory

    def introduce_new_object(self, state, *, expected_revision, expected_inventory):
        self.write_audio(uuid4(), _synthetic_wav(), expected_revision=expected_revision)
        return original_save(
            self, state, expected_revision=expected_revision, expected_inventory=expected_inventory
        )

    monkeypatch.setattr(
        ProtectedStateStore, "save_with_verified_audio_inventory", introduce_new_object
    )
    before = store.path.read_bytes()
    with pytest.raises(DataStoreError):
        apply_legacy_audio_mapping(store, source, plan, confirmed=True)
    assert store.path.read_bytes() == before
    _assert_source(source, expected)


def _selection_fixture(
    tmp_path: Path, *, valid_wav: bool = True, logical_reference: bool = True,
) -> tuple[Path, Path, UUID, TestOnlyProtector, dict[str, bytes]]:
    root, source = tmp_path / "registry", tmp_path / "source"
    (root / SLOTS_DIRECTORY).mkdir(parents=True)
    expected = _legacy_source(source)
    if valid_wav:
        expected["audio/synthetic.wav"] = _synthetic_wav()
        (source / "audio/synthetic.wav").write_bytes(expected["audio/synthetic.wav"])
    if logical_reference:
        history = json.loads(expected["patient_history.json"])
        history["records"]["voice"][0]["audio_saved_path"] = (
            AUDIO_REFERENCE_PREFIX + "audio/synthetic.wav"
        )
        expected["patient_history.json"] = json.dumps(history).encode()
        (source / "patient_history.json").write_bytes(expected["patient_history.json"])
    protector = TestOnlyProtector()
    slot = uuid4()
    stage_closed_legacy_profile(source, root / SLOTS_DIRECTORY / slot.hex, protector)
    return root, source, slot, protector, expected


def test_initial_selection_and_reopen_without_plaintext_fallback(tmp_path: Path) -> None:
    root, source, slot, protector, expected = _selection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    marker = root / SELECTION_FILE
    stage = root / SLOTS_DIRECTORY / slot.hex
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    original = store.load()
    before = {p.relative_to(stage): p.read_bytes() for p in stage.rglob("*") if p.is_file()}
    with pytest.raises(DataStoreError):
        registry.open_selected()
    assert not marker.exists()
    plan = registry.review_initial(slot)
    assert plan.ready
    assert plan.profile_id == original.profile_id
    assert not marker.exists()
    with pytest.raises(DataStoreError):
        registry.select_initial(plan, confirmed=False)
    assert not marker.exists()
    registry.select_initial(plan, confirmed=True)
    selection_bytes = marker.read_bytes()
    assert slot.hex.encode() not in selection_bytes
    assert original.profile_id.hex.encode() not in selection_bytes
    assert expected[".voice_metrics.key"].strip() not in selection_bytes
    assert before == {p.relative_to(stage): p.read_bytes() for p in stage.rglob("*") if p.is_file()}
    reopened = ProtectedProfileSelection(root, protector).open_selected()
    assert reopened.read_recording(
        AUDIO_REFERENCE_PREFIX + "audio/synthetic.wav"
    ) == _synthetic_wav()
    state = reopened.load()
    state["profile"]["first_name"] = "synthetic-new-name"
    reopened.save(state)
    assert marker.read_bytes() == selection_bytes
    assert (
        ProtectedProfileSelection(root, protector).open_selected().load()["profile"]["first_name"]
        == "synthetic-new-name"
    )
    assert not list(root.rglob("*.wav"))
    with pytest.raises(DataStoreError):
        registry.select_initial(plan, confirmed=True)
    assert marker.read_bytes() == selection_bytes
    _assert_source(source, expected)
    # A missing marker is recovery, not an instruction to select a nearby slot.
    marker.unlink()
    with pytest.raises(DataStoreError):
        registry.open_selected()
    assert not marker.exists()
    assert store.load().profile_id == original.profile_id


@pytest.mark.parametrize(
    ("valid_wav", "logical_reference", "invalid", "unresolved"),
    [(False, True, 1, 0), (True, False, 0, 1), (False, False, 1, 1)],
)
def test_initial_selection_refuses_unresolved_or_invalid_recordings(
    tmp_path: Path, valid_wav: bool, logical_reference: bool, invalid: int, unresolved: int,
) -> None:
    root, source, slot, protector, expected = _selection_fixture(
        tmp_path, valid_wav=valid_wav, logical_reference=logical_reference
    )
    registry = ProtectedProfileSelection(root, protector)
    plan = registry.review_initial(slot)
    assert plan.invalid_recordings == invalid
    assert plan.unresolved_references == unresolved
    assert not plan.ready
    with pytest.raises(DataStoreError):
        registry.select_initial(plan, confirmed=True)
    assert not (root / SELECTION_FILE).exists()
    _assert_source(source, expected)


@pytest.mark.parametrize("damage", ["marker", "wrong-key", "wrong-id", "missing-slot", "state"])
def test_open_selected_fails_closed_even_with_another_valid_slot(
    tmp_path: Path, damage: str,
) -> None:
    root, source, slot, protector, expected = _selection_fixture(tmp_path)
    alternate = root / SLOTS_DIRECTORY / uuid4().hex
    stage_closed_legacy_profile(source, alternate, protector)
    registry = ProtectedProfileSelection(root, protector)
    registry.select_initial(registry.review_initial(slot), confirmed=True)
    marker = root / SELECTION_FILE
    stage = root / SLOTS_DIRECTORY / slot.hex
    if damage == "marker":
        marker.write_bytes(b"synthetic-damaged")
    elif damage == "wrong-key":
        registry = ProtectedProfileSelection(root, TestOnlyProtector())
    elif damage == "wrong-id":
        selector = ProtectedStateStore(marker, protector)
        snapshot = selector.load()
        value = {**snapshot.state, "profile_id": uuid4().hex}
        selector.save(value, expected_revision=snapshot.revision)
    elif damage == "missing-slot":
        stage.rename(root / SLOTS_DIRECTORY / uuid4().hex)
    else:
        (stage / "profile.ttstate").write_bytes(b"synthetic-damaged")
    before = marker.read_bytes()
    with pytest.raises(DataStoreError):
        registry.open_selected()
    assert marker.read_bytes() == before
    _assert_source(source, expected)


@pytest.mark.parametrize("change", ["state", "inventory", "damaged"])
def test_initial_selection_rejects_stale_review(tmp_path: Path, change: str) -> None:
    root, source, slot, protector, expected = _selection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    plan = registry.review_initial(slot)
    store = ProtectedStateStore(root / SLOTS_DIRECTORY / slot.hex / "profile.ttstate", protector)
    first = store.load()
    if change == "state":
        store.save(first.state, expected_revision=first.revision)
    elif change == "inventory":
        store.write_audio(uuid4(), _synthetic_wav(), expected_revision=first.revision)
    else:
        object_id = plan.inventory[0].object_id
        path = store.path.with_name(store.path.name + ".audio") / (object_id.hex + ".ttaudio")
        path.write_bytes(b"synthetic-damaged")
    with pytest.raises(DataStoreError):
        registry.select_initial(plan, confirmed=True)
    assert not (root / SELECTION_FILE).exists()
    _assert_source(source, expected)


def test_initial_selector_rechecks_locked_stage_after_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, source, slot, protector, expected = _selection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    plan = registry.review_initial(slot)
    original = ProtectedStateStore._locked_verified_snapshot

    def changed(self, *, expected_revision, expected_inventory):
        self.write_audio(uuid4(), _synthetic_wav(), expected_revision=expected_revision)
        return original(
            self, expected_revision=expected_revision, expected_inventory=expected_inventory
        )

    monkeypatch.setattr(ProtectedStateStore, "_locked_verified_snapshot", changed)
    with pytest.raises(DataStoreError):
        registry.select_initial(plan, confirmed=True)
    assert not (root / SELECTION_FILE).exists()
    _assert_source(source, expected)


@pytest.mark.parametrize("after_publish", [False, True])
def test_initial_selection_uncertain_publication_never_deletes_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_publish: bool,
) -> None:
    root, source, slot, protector, expected = _selection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    plan = registry.review_initial(slot)
    original = ProtectedStateStore.create

    def fail(self, state):
        if self.path.name != SELECTION_FILE:
            return original(self, state)
        if after_publish:
            original(self, state)
        raise DataStoreError("Synthetic selection publication failure.")

    with monkeypatch.context() as patch:
        patch.setattr(ProtectedStateStore, "create", fail)
        with pytest.raises(DataStoreError):
            registry.select_initial(plan, confirmed=True)
    assert (root / SELECTION_FILE).exists() is after_publish
    if after_publish:
        assert registry.open_selected().read_recording(
            AUDIO_REFERENCE_PREFIX + "audio/synthetic.wav"
        ) == _synthetic_wav()
    else:
        with pytest.raises(DataStoreError):
            registry.open_selected()
    _assert_source(source, expected)


def test_initial_selection_has_one_no_clobber_winner(tmp_path: Path) -> None:
    root, source, first_slot, protector, expected = _selection_fixture(tmp_path)
    second_slot = uuid4()
    stage_closed_legacy_profile(source, root / SLOTS_DIRECTORY / second_slot.hex, protector)
    registry = ProtectedProfileSelection(root, protector)
    plans = [registry.review_initial(slot) for slot in (first_slot, second_slot)]
    barrier = Barrier(2)

    def attempt(plan):
        barrier.wait(timeout=10)
        try:
            registry.select_initial(plan, confirmed=True)
            return True
        except DataStoreError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, plans))
    assert results.count(True) == 1
    marker = ProtectedStateStore(root / SELECTION_FILE, protector).load()
    winner = plans[results.index(True)]
    assert marker.state["profile_id"] == winner.profile_id.hex
    assert marker.state["slot_id"] == winner.slot_id.hex
    assert registry.open_selected().read_recording(
        AUDIO_REFERENCE_PREFIX + "audio/synthetic.wav"
    ) == _synthetic_wav()
    _assert_source(source, expected)


def test_selection_refuses_legacy_root_and_no_implicit_creation(tmp_path: Path) -> None:
    source = tmp_path / "source"
    expected = _legacy_source(source)
    protector = TestOnlyProtector()
    for root in (source, tmp_path / "missing"):
        registry = ProtectedProfileSelection(root, protector)
        with pytest.raises(DataStoreError):
            registry.review_initial(uuid4())
        with pytest.raises(DataStoreError):
            registry.open_selected()
        assert not (root / SELECTION_FILE).exists()
    assert not (tmp_path / "missing").exists()
    _assert_source(source, expected)


def test_fresh_protected_stage_onboarding_and_portable_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "registry"
    (root / SLOTS_DIRECTORY).mkdir(parents=True)
    source = tmp_path / "unrelated-legacy"
    original = _legacy_source(source)
    protector, slot = TestOnlyProtector(), uuid4()
    registry = ProtectedProfileSelection(root, protector)

    def unexpected_key_file(_self: VoicePrivacyService, *_args, **_kwargs) -> None:
        pytest.fail("Fresh protected setup must not create a plaintext voice key.")

    monkeypatch.setattr(VoicePrivacyService, "__init__", unexpected_key_file)
    with pytest.raises(DataStoreError):
        registry.stage_fresh_initial(slot, confirmed=False)
    assert not list((root / SLOTS_DIRECTORY).iterdir())
    plan = registry.stage_fresh_initial(slot, confirmed=True)
    assert plan.ready and not plan.inventory
    assert not (root / SELECTION_FILE).exists()
    with pytest.raises(DataStoreError):
        registry.open_selected()
    stage = root / SLOTS_DIRECTORY / slot.hex
    store = ProtectedStateStore(stage / "profile.ttstate", protector)
    documents = snapshot_completed_stage(store)
    assert set(documents) == {
        "patient_profile.json", "patient_history.json", ".voice_metrics.key"
    }
    assert not json.loads(documents["patient_profile.json"])["profile"]["onboarding_completed"]
    assert json.loads(documents["patient_history.json"])["records"]["voice"] == []
    key = documents[".voice_metrics.key"]
    assert key != original[".voice_metrics.key"].strip()
    assert Fernet(key).decrypt(Fernet(key).encrypt(b"synthetic")) == b"synthetic"
    before = store.path.read_bytes()
    assert key not in before
    assert registry.review_initial(slot) == plan
    registry.select_initial(plan, confirmed=True)
    service = AppService(
        repository=registry.open_selected(), contacts_path=tmp_path / "contacts.json",
    )
    assert service.needs_onboarding()
    service.complete_onboarding("synthetic-fresh-name")
    reopened = AppService(
        repository=registry.open_selected(), contacts_path=tmp_path / "contacts.json",
    )
    assert not reopened.needs_onboarding()
    assert reopened.get_state()["profile"]["first_name"] == "synthetic-fresh-name"
    assert b"synthetic-fresh-name" not in store.path.read_bytes()
    assert not list(root.rglob("*.json"))
    assert not list(root.rglob(".voice_metrics.key"))
    assert not list(root.rglob("*.wav"))
    backup = tmp_path / "fresh.ttbackup"
    export_completed_stage(store, backup, _PORTABLE_PASSWORD)
    other = TestOnlyProtector()
    restored = tmp_path / "restored-fresh"
    result = restore_to_new_stage(backup, restored, _PORTABLE_PASSWORD, other)
    assert result.profile_id != plan.profile_id
    assert snapshot_completed_stage(
        ProtectedStateStore(restored / "profile.ttstate", other)
    ) == snapshot_completed_stage(store)
    _assert_source(source, original)


@pytest.mark.parametrize("existing", ["slot", "selector", "lock", "unexpected"])
def test_fresh_protected_stage_requires_pristine_registry(
    tmp_path: Path, existing: str,
) -> None:
    root = tmp_path / "registry"
    slots = root / SLOTS_DIRECTORY
    slots.mkdir(parents=True)
    if existing == "slot":
        old = slots / uuid4().hex
        old.mkdir()
        old /= "profile.ttstate"
    elif existing == "selector":
        old = root / SELECTION_FILE
    elif existing == "lock":
        old = root / (SELECTION_FILE + ".lock")
    else:
        old = root / "legacy.json"
    old.write_bytes(b"synthetic-preserved")
    before = tuple(root.rglob("*"))
    registry = ProtectedProfileSelection(root, TestOnlyProtector())
    with pytest.raises(DataStoreError):
        registry.stage_fresh_initial(uuid4(), confirmed=True)
    assert old.read_bytes() == b"synthetic-preserved"
    assert set(root.rglob("*")) == set(before)


def test_fresh_stage_failed_publication_never_retries_or_selects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "registry"
    slots = root / SLOTS_DIRECTORY
    slots.mkdir(parents=True)
    registry = ProtectedProfileSelection(root, TestOnlyProtector())
    slot = uuid4()

    def fail(_source, _destination) -> None:
        raise OSError("synthetic link failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", fail)
        with pytest.raises(DataStoreError):
            registry.stage_fresh_initial(slot, confirmed=True)
    assert (slots / slot.hex).is_dir()
    assert not (root / SELECTION_FILE).exists()
    before = set(root.rglob("*"))
    with pytest.raises(DataStoreError):
        registry.stage_fresh_initial(uuid4(), confirmed=True)
    assert set(root.rglob("*")) == before
    assert not list(root.rglob("*.json"))
    assert not list(root.rglob(".voice_metrics.key"))


def test_concurrent_fresh_stage_same_slot_never_overwrites(tmp_path: Path) -> None:
    root = tmp_path / "registry"
    slots = root / SLOTS_DIRECTORY
    slots.mkdir(parents=True)
    registry = ProtectedProfileSelection(root, TestOnlyProtector())
    slot = uuid4()
    barrier = Barrier(2)

    def attempt(_index: int) -> bool:
        barrier.wait(timeout=10)
        try:
            registry.stage_fresh_initial(slot, confirmed=True)
            return True
        except DataStoreError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert results.count(True) == 1
    assert {path.name for path in slots.iterdir()} == {slot.hex}
    assert registry.review_initial(slot).ready
    assert not (root / SELECTION_FILE).exists()


def _reselection_fixture(
    tmp_path: Path, *, alternatives: int = 1,
) -> tuple[Path, Path, UUID, list[UUID], TestOnlyProtector, dict[str, bytes]]:
    root, source, first, protector, expected = _selection_fixture(tmp_path)
    others = [uuid4() for _ in range(alternatives)]
    for slot in others:
        stage_closed_legacy_profile(source, root / SLOTS_DIRECTORY / slot.hex, protector)
    registry = ProtectedProfileSelection(root, protector)
    registry.select_initial(registry.review_initial(first), confirmed=True)
    return root, source, first, others, protector, expected


def _profile_tree_bytes(root: Path) -> dict[Path, bytes]:
    slots = root / SLOTS_DIRECTORY
    return {p.relative_to(slots): p.read_bytes() for p in slots.rglob("*") if p.is_file()}


def test_explicit_reselection_and_reviewed_return(tmp_path: Path) -> None:
    root, source, first, others, protector, expected = _reselection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    second = others[0]
    target = ProtectedApplicationRepository(
        ProtectedStateStore(root / SLOTS_DIRECTORY / second.hex / "profile.ttstate", protector)
    )
    state = target.load()
    state["profile"]["first_name"] = "synthetic-other-profile"
    target.save(state)
    marker = ProtectedStateStore(root / SELECTION_FILE, protector)
    initial = marker.load()
    before = _profile_tree_bytes(root)
    plan = registry.review_reselection(second)
    assert plan.ready and plan.current.slot_id == first and plan.target.slot_id == second
    assert marker.load() == initial
    with pytest.raises(DataStoreError):
        registry.reselect(plan, confirmed=False)
    assert marker.load() == initial
    registry.reselect(plan, confirmed=True)
    switched = marker.load()
    assert switched.profile_id == initial.profile_id
    assert switched.revision != initial.revision
    assert switched.state["slot_id"] == second.hex
    assert registry.open_selected().load()["profile"]["first_name"] == "synthetic-other-profile"
    assert _profile_tree_bytes(root) == before
    reverse = registry.review_reselection(first)
    registry.reselect(reverse, confirmed=True)
    assert marker.load().state == initial.state
    assert marker.load().revision != initial.revision
    assert registry.open_selected().load()["profile"]["first_name"] != "synthetic-other-profile"
    with pytest.raises(DataStoreError):
        registry.reselect(plan, confirmed=True)
    assert _profile_tree_bytes(root) == before
    assert not list(root.rglob("*.wav"))
    _assert_source(source, expected)


@pytest.mark.parametrize("role", ["current", "target"])
@pytest.mark.parametrize("change", ["state", "inventory", "damaged"])
def test_reselection_rejects_stale_stage(
    tmp_path: Path, role: str, change: str,
) -> None:
    root, source, _, others, protector, expected = _reselection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    plan = registry.review_reselection(others[0])
    reviewed = plan.current if role == "current" else plan.target
    store = ProtectedStateStore(
        root / SLOTS_DIRECTORY / reviewed.slot_id.hex / "profile.ttstate", protector
    )
    snapshot = store.load()
    if change == "state":
        store.save(snapshot.state, expected_revision=snapshot.revision)
    elif change == "inventory":
        store.write_audio(uuid4(), _synthetic_wav(), expected_revision=snapshot.revision)
    else:
        store.path.write_bytes(b"synthetic-damaged")
    marker = root / SELECTION_FILE
    before = marker.read_bytes()
    stage_bytes = _profile_tree_bytes(root)
    with pytest.raises(DataStoreError):
        registry.reselect(plan, confirmed=True)
    assert marker.read_bytes() == before
    assert _profile_tree_bytes(root) == stage_bytes
    _assert_source(source, expected)


@pytest.mark.parametrize("damage", ["missing", "corrupt", "identity", "revision"])
def test_reselection_never_repairs_selector(tmp_path: Path, damage: str) -> None:
    root, source, first, others, protector, expected = _reselection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    plan = registry.review_reselection(others[0])
    selector = ProtectedStateStore(root / SELECTION_FILE, protector)
    if damage == "missing":
        selector.path.unlink()
    elif damage == "corrupt":
        selector.path.write_bytes(b"synthetic-damaged")
    else:
        snapshot = selector.load()
        value = snapshot.state.copy()
        if damage == "identity":
            value["profile_id"] = uuid4().hex
        selector.save(value, expected_revision=snapshot.revision)
    before = selector.path.read_bytes() if selector.path.exists() else None
    with pytest.raises(DataStoreError):
        registry.reselect(plan, confirmed=True)
    if damage != "revision":
        with pytest.raises(DataStoreError):
            registry.review_reselection(others[0])
    else:
        assert registry.review_reselection(others[0]) != plan
    with pytest.raises(DataStoreError):
        registry.review_reselection(first)
    assert (selector.path.read_bytes() if selector.path.exists() else None) == before
    _assert_source(source, expected)


@pytest.mark.parametrize("after_publish", [False, True])
def test_reselection_uncertain_publication_never_automatically_reverts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_publish: bool,
) -> None:
    root, source, first, others, protector, expected = _reselection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    plan = registry.review_reselection(others[0])
    before = _profile_tree_bytes(root)
    original = ProtectedStateStore.save

    def fail(
        self: ProtectedStateStore, state: dict[str, Any], *, expected_revision: str,
    ) -> ProtectedSnapshot:
        if self.path.name != SELECTION_FILE:
            return original(self, state, expected_revision=expected_revision)
        if after_publish:
            original(self, state, expected_revision=expected_revision)
        raise DataStoreError("Synthetic switch publication failure.")

    with monkeypatch.context() as patch:
        patch.setattr(ProtectedStateStore, "save", fail)
        with pytest.raises(DataStoreError):
            registry.reselect(plan, confirmed=True)
    marker = ProtectedStateStore(root / SELECTION_FILE, protector).load()
    assert marker.state["slot_id"] == (others[0] if after_publish else first).hex
    registry.open_selected()
    assert _profile_tree_bytes(root) == before
    _assert_source(source, expected)


def test_reselection_competing_switches_have_one_winner(tmp_path: Path) -> None:
    root, source, _, others, protector, expected = _reselection_fixture(
        tmp_path, alternatives=2,
    )
    registry = ProtectedProfileSelection(root, protector)
    plans = [registry.review_reselection(slot) for slot in others]
    before = _profile_tree_bytes(root)
    barrier = Barrier(2)

    def attempt(plan: ProfileReselectionPlan) -> bool:
        barrier.wait(timeout=10)
        try:
            registry.reselect(plan, confirmed=True)
            return True
        except DataStoreError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, plans))
    assert results.count(True) == 1
    marker = ProtectedStateStore(root / SELECTION_FILE, protector).load()
    winner = plans[results.index(True)]
    assert marker.state["slot_id"] == winner.target.slot_id.hex
    assert marker.state["profile_id"] == winner.target.profile_id.hex
    registry.open_selected()
    assert _profile_tree_bytes(root) == before
    _assert_source(source, expected)


def test_missing_selection_requires_explicit_review_and_confirmation(tmp_path: Path) -> None:
    root, source, first, others, protector, expected = _reselection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    selector = ProtectedStateStore(root / SELECTION_FILE, protector)
    initial = selector.load()
    before = _profile_tree_bytes(root)
    selector.path.unlink()
    lock_bytes = selector.lock_path.read_bytes()
    with pytest.raises(DataStoreError):
        registry.open_selected()
    with pytest.raises(DataStoreError):
        registry.review_initial(first)
    plan = registry.review_missing_recovery(others[0])
    assert plan.ready and plan.target.slot_id == others[0]
    assert not selector.path.exists()
    with pytest.raises(DataStoreError):
        registry.recover_missing_selection(plan, confirmed=False)
    assert not selector.path.exists()
    registry.recover_missing_selection(plan, confirmed=True)
    recovered = selector.load()
    assert recovered.profile_id != initial.profile_id
    assert recovered.state["slot_id"] == others[0].hex
    assert recovered.state["profile_id"] == plan.target.profile_id.hex
    assert others[0].hex.encode() not in selector.path.read_bytes()
    assert registry.open_selected().read_recording(
        AUDIO_REFERENCE_PREFIX + "audio/synthetic.wav"
    ) == _synthetic_wav()
    assert _profile_tree_bytes(root) == before
    assert selector.lock_path.read_bytes() == lock_bytes
    with pytest.raises(DataStoreError):
        registry.recover_missing_selection(plan, confirmed=True)
    assert selector.load() == recovered
    _assert_source(source, expected)


@pytest.mark.parametrize(
    "damage", ["present", "corrupt", "missing-lock", "unsafe-lock", "wrong-key"],
)
def test_missing_selection_recovery_refuses_ambiguous_or_present_marker(
    tmp_path: Path, damage: str,
) -> None:
    root, source, _, others, protector, expected = _reselection_fixture(tmp_path)
    selector = ProtectedStateStore(root / SELECTION_FILE, protector)
    if damage == "corrupt":
        selector.path.write_bytes(b"synthetic-damaged")
    elif damage != "present":
        selector.path.unlink()
        if damage in {"missing-lock", "unsafe-lock"}:
            selector.lock_path.unlink()
        if damage == "unsafe-lock":
            selector.lock_path.mkdir()
    registry = ProtectedProfileSelection(
        root, TestOnlyProtector() if damage == "wrong-key" else protector
    )
    before = selector.path.read_bytes() if selector.path.exists() else None
    profiles = _profile_tree_bytes(root)
    with pytest.raises(DataStoreError):
        registry.review_missing_recovery(others[0])
    assert (selector.path.read_bytes() if selector.path.exists() else None) == before
    assert _profile_tree_bytes(root) == profiles
    _assert_source(source, expected)


@pytest.mark.parametrize("change", ["state", "inventory", "damaged", "lock-loss", "new-marker"])
def test_missing_selection_recovery_rejects_stale_review(tmp_path: Path, change: str) -> None:
    root, source, first, others, protector, expected = _reselection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    selector = ProtectedStateStore(root / SELECTION_FILE, protector)
    initial = selector.load()
    selector.path.unlink()
    plan = registry.review_missing_recovery(others[0])
    stage = ProtectedStateStore(
        root / SLOTS_DIRECTORY / plan.target.slot_id.hex / "profile.ttstate", protector
    )
    snapshot = stage.load()
    if change == "state":
        stage.save(snapshot.state, expected_revision=snapshot.revision)
    elif change == "inventory":
        stage.write_audio(uuid4(), _synthetic_wav(), expected_revision=snapshot.revision)
    elif change == "damaged":
        stage.path.write_bytes(b"synthetic-damaged")
    elif change == "lock-loss":
        selector.lock_path.unlink()
    else:
        selector.create(initial.state)
        assert selector.load().state["slot_id"] == first.hex
    before = selector.path.read_bytes() if selector.path.exists() else None
    profiles = _profile_tree_bytes(root)
    with pytest.raises(DataStoreError):
        registry.recover_missing_selection(plan, confirmed=True)
    assert (selector.path.read_bytes() if selector.path.exists() else None) == before
    assert _profile_tree_bytes(root) == profiles
    _assert_source(source, expected)


@pytest.mark.parametrize("valid_wav,logical_reference", [(False, True), (True, False)])
def test_missing_selection_recovery_refuses_unready_profile(
    tmp_path: Path, valid_wav: bool, logical_reference: bool,
) -> None:
    root, source, slot, protector, expected = _selection_fixture(
        tmp_path, valid_wav=valid_wav, logical_reference=logical_reference
    )
    selector = ProtectedStateStore(root / SELECTION_FILE, protector)
    # A previous attempted marker publication may have left only its lock.
    selector.lock_path.touch()
    registry = ProtectedProfileSelection(root, protector)
    before = _profile_tree_bytes(root)
    with pytest.raises(DataStoreError):
        registry.review_missing_recovery(slot)
    assert not selector.path.exists()
    assert _profile_tree_bytes(root) == before
    _assert_source(source, expected)


@pytest.mark.parametrize("after_publish", [False, True])
def test_missing_selection_recovery_preserves_uncertain_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_publish: bool,
) -> None:
    root, source, _, others, protector, expected = _reselection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    selector = ProtectedStateStore(root / SELECTION_FILE, protector)
    selector.path.unlink()
    plan = registry.review_missing_recovery(others[0])
    profiles = _profile_tree_bytes(root)
    original = ProtectedStateStore.create

    def fail(self: ProtectedStateStore, state: dict[str, Any]) -> ProtectedSnapshot:
        if self.path.name != SELECTION_FILE:
            return original(self, state)
        if after_publish:
            original(self, state)
        raise DataStoreError("Synthetic recovery publication failure.")

    with monkeypatch.context() as patch:
        patch.setattr(ProtectedStateStore, "create", fail)
        with pytest.raises(DataStoreError):
            registry.recover_missing_selection(plan, confirmed=True)
    assert selector.path.exists() is after_publish
    assert selector.lock_path.is_file()
    if after_publish:
        assert selector.load().state["slot_id"] == others[0].hex
        registry.open_selected()
    else:
        with pytest.raises(DataStoreError):
            registry.open_selected()
        assert registry.review_missing_recovery(others[0]) == plan
    assert _profile_tree_bytes(root) == profiles
    _assert_source(source, expected)


def test_missing_selection_recovery_competing_reviews_create_only_one_marker(
    tmp_path: Path,
) -> None:
    root, source, _, others, protector, expected = _reselection_fixture(tmp_path, alternatives=2)
    registry = ProtectedProfileSelection(root, protector)
    selector = ProtectedStateStore(root / SELECTION_FILE, protector)
    selector.path.unlink()
    plans = [registry.review_missing_recovery(slot) for slot in others]
    before = _profile_tree_bytes(root)
    barrier = Barrier(2)

    def attempt(plan: MissingSelectionRecoveryPlan) -> bool:
        barrier.wait(timeout=10)
        try:
            registry.recover_missing_selection(plan, confirmed=True)
            return True
        except DataStoreError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, plans))
    assert results.count(True) == 1
    winner = plans[results.index(True)]
    recovered = selector.load()
    assert recovered.state["slot_id"] == winner.target.slot_id.hex
    assert recovered.state["profile_id"] == winner.target.profile_id.hex
    registry.open_selected()
    assert _profile_tree_bytes(root) == before
    _assert_source(source, expected)


def _truncate_recognized_selector(selector: ProtectedStateStore) -> bytes:
    raw = selector.path.read_bytes()[:5]
    assert raw == b"TTPS\x01"
    selector.path.write_bytes(raw)
    return raw


def test_corrupt_selection_recovery_preserves_reviewed_evidence(tmp_path: Path) -> None:
    root, source, first, others, protector, expected = _reselection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    selector = ProtectedStateStore(root / SELECTION_FILE, protector)
    initial = selector.load()
    before = _profile_tree_bytes(root)
    raw = _truncate_recognized_selector(selector)
    plan = registry.review_corrupt_recovery(others[0])
    assert plan.target.slot_id == others[0] and plan.ready
    assert plan.marker_sha256 == hashlib.sha256(raw).hexdigest()
    assert plan.marker_size == len(raw)
    directory = root / RECOVERY_DIRECTORY
    assert not directory.exists()
    with pytest.raises(DataStoreError):
        registry.recover_corrupt_selection(plan, confirmed=False)
    assert selector.path.read_bytes() == raw and not directory.exists()
    registry.recover_corrupt_selection(plan, confirmed=True)
    evidence = directory / (plan.marker_sha256 + ".ttstate")
    assert evidence.read_bytes() == raw
    recovered = selector.load()
    assert recovered.profile_id != initial.profile_id
    assert recovered.state["slot_id"] == others[0].hex
    assert recovered.state["profile_id"] == plan.target.profile_id.hex
    registry.open_selected()
    assert _profile_tree_bytes(root) == before
    with pytest.raises(DataStoreError):
        registry.recover_corrupt_selection(plan, confirmed=True)
    assert evidence.read_bytes() == raw and selector.load() == recovered
    selector.path.unlink()
    selector.lock_path.unlink()
    with pytest.raises(DataStoreError):
        registry.review_initial(first)
    assert evidence.read_bytes() == raw
    _assert_source(source, expected)


@pytest.mark.parametrize("damage", ["healthy", "unknown", "bad-tag", "wrong-key", "missing-lock"])
def test_corrupt_selection_recovery_refuses_ambiguous_evidence(
    tmp_path: Path, damage: str,
) -> None:
    root, source, _, others, protector, expected = _reselection_fixture(tmp_path)
    selector = ProtectedStateStore(root / SELECTION_FILE, protector)
    if damage == "unknown":
        selector.path.write_bytes(b"TTPS\x02")
    elif damage == "bad-tag":
        raw = selector.path.read_bytes()
        selector.path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    elif damage == "wrong-key":
        # A structurally intact marker wrapped by another key domain.
        selector.path.unlink()
        ProtectedStateStore(selector.path, TestOnlyProtector()).create({"synthetic": True})
    elif damage == "missing-lock":
        _truncate_recognized_selector(selector)
        selector.lock_path.unlink()
    registry = ProtectedProfileSelection(root, protector)
    before = selector.path.read_bytes()
    profiles = _profile_tree_bytes(root)
    with pytest.raises(DataStoreError):
        registry.review_corrupt_recovery(others[0])
    assert selector.path.read_bytes() == before
    assert not (root / RECOVERY_DIRECTORY).exists()
    assert _profile_tree_bytes(root) == profiles
    _assert_source(source, expected)


@pytest.mark.parametrize("change", ["marker", "stage", "evidence"])
def test_corrupt_selection_recovery_rejects_stale_or_conflicting_review(
    tmp_path: Path, change: str,
) -> None:
    root, source, _, others, protector, expected = _reselection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    selector = ProtectedStateStore(root / SELECTION_FILE, protector)
    raw = _truncate_recognized_selector(selector)
    plan = registry.review_corrupt_recovery(others[0])
    directory = root / RECOVERY_DIRECTORY
    if change == "marker":
        selector.path.write_bytes(raw + b"\x00")
    elif change == "stage":
        stage = registry._stage(others[0])
        snapshot = stage.load()
        stage.save(snapshot.state, expected_revision=snapshot.revision)
    else:
        directory.mkdir()
        (directory / (plan.marker_sha256 + ".ttstate")).write_bytes(b"conflict")
    before = selector.path.read_bytes()
    profiles = _profile_tree_bytes(root)
    with pytest.raises(DataStoreError):
        registry.recover_corrupt_selection(plan, confirmed=True)
    assert selector.path.read_bytes() == before
    assert _profile_tree_bytes(root) == profiles
    if change == "evidence":
        assert (directory / (plan.marker_sha256 + ".ttstate")).read_bytes() == b"conflict"
    _assert_source(source, expected)


@pytest.mark.parametrize("after_publish", [False, True])
def test_corrupt_selection_uncertain_publication_retains_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_publish: bool,
) -> None:
    root, source, _, others, protector, expected = _reselection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    selector = ProtectedStateStore(root / SELECTION_FILE, protector)
    raw = _truncate_recognized_selector(selector)
    plan = registry.review_corrupt_recovery(others[0])
    profiles = _profile_tree_bytes(root)
    original = protected_state_store._write_ciphertext

    def fail(path: Path, content: bytes, *, create: bool) -> None:
        if path.name != SELECTION_FILE:
            original(path, content, create=create)
            return
        if after_publish:
            original(path, content, create=create)
        raise DataStoreError("Synthetic damaged-selection publication failure.")

    with monkeypatch.context() as patch:
        patch.setattr(protected_state_store, "_write_ciphertext", fail)
        with pytest.raises(DataStoreError):
            registry.recover_corrupt_selection(plan, confirmed=True)
    evidence = root / RECOVERY_DIRECTORY / (plan.marker_sha256 + ".ttstate")
    assert evidence.read_bytes() == raw
    if after_publish:
        assert selector.load().state["slot_id"] == others[0].hex
        registry.open_selected()
    else:
        assert selector.path.read_bytes() == raw
        assert registry.review_corrupt_recovery(others[0]) == plan
    assert _profile_tree_bytes(root) == profiles
    _assert_source(source, expected)


def test_corrupt_selection_competing_reviews_publish_one_marker(tmp_path: Path) -> None:
    root, source, _, others, protector, expected = _reselection_fixture(
        tmp_path, alternatives=2,
    )
    registry = ProtectedProfileSelection(root, protector)
    selector = ProtectedStateStore(root / SELECTION_FILE, protector)
    raw = _truncate_recognized_selector(selector)
    plans = [registry.review_corrupt_recovery(slot) for slot in others]
    before = _profile_tree_bytes(root)
    barrier = Barrier(2)

    def attempt(plan: CorruptSelectionRecoveryPlan) -> bool:
        barrier.wait(timeout=10)
        try:
            registry.recover_corrupt_selection(plan, confirmed=True)
            return True
        except DataStoreError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, plans))
    assert results.count(True) == 1
    winner = plans[results.index(True)]
    assert selector.load().state["slot_id"] == winner.target.slot_id.hex
    evidence = root / RECOVERY_DIRECTORY / (winner.marker_sha256 + ".ttstate")
    assert evidence.read_bytes() == raw
    assert list(evidence.parent.iterdir()) == [evidence]
    registry.open_selected()
    assert _profile_tree_bytes(root) == before
    _assert_source(source, expected)


def _registry_bytes(root: Path) -> dict[Path, bytes | None]:
    return {
        path.relative_to(root): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


def test_empty_registry_diagnosis_is_not_setup(tmp_path: Path) -> None:
    root = tmp_path / "registry"
    (root / SLOTS_DIRECTORY).mkdir(parents=True)
    registry = ProtectedProfileSelection(root, TestOnlyProtector())
    before = _registry_bytes(root)
    assert registry.inspect_selection() is SelectionCondition.EMPTY_WITHOUT_HISTORY_EVIDENCE
    assert _registry_bytes(root) == before
    # Setup is a separate explicit choice.
    with pytest.raises(DataStoreError):
        registry.stage_fresh_initial(uuid4(), confirmed=False)
    assert _registry_bytes(root) == before


@pytest.mark.parametrize(
    ("damage", "condition"),
    [
        ("healthy", SelectionCondition.AUTHENTICATED_MARKER),
        ("missing", SelectionCondition.MISSING_WITH_LOCK),
        ("missing-both", SelectionCondition.HISTORY_AMBIGUOUS),
        ("missing-lock", SelectionCondition.HISTORY_AMBIGUOUS),
        ("structural", SelectionCondition.STRUCTURAL_DAMAGE),
        ("unknown", SelectionCondition.UNRECOGNIZED_FORMAT),
        ("bad-tag", SelectionCondition.AUTHENTICATION_OR_KEY_FAILURE),
        ("wrong-key", SelectionCondition.AUTHENTICATION_OR_KEY_FAILURE),
        ("invalid-schema", SelectionCondition.AUTHENTICATED_INVALID_MARKER),
        ("unsafe-lock", SelectionCondition.UNAVAILABLE),
        ("unsafe-marker", SelectionCondition.UNAVAILABLE),
        ("unsafe-root", SelectionCondition.UNAVAILABLE),
    ],
)
def test_selection_diagnosis_preserves_exact_registry(
    tmp_path: Path, damage: str, condition: SelectionCondition,
) -> None:
    root, source, _, others, protector, expected = _reselection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    selector = ProtectedStateStore(root / SELECTION_FILE, protector)
    if damage in {"missing", "missing-both", "unsafe-marker"}:
        selector.path.unlink()
        if damage == "unsafe-marker":
            selector.path.mkdir()
    if damage in {"missing-both", "missing-lock", "unsafe-lock"}:
        selector.lock_path.unlink()
        if damage == "unsafe-lock":
            selector.lock_path.mkdir()
    if damage == "structural":
        _truncate_recognized_selector(selector)
    elif damage == "unknown":
        selector.path.write_bytes(b"TTPS\x02")
    elif damage == "bad-tag":
        raw = selector.path.read_bytes()
        selector.path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    elif damage == "wrong-key":
        registry = ProtectedProfileSelection(root, TestOnlyProtector())
    elif damage == "invalid-schema":
        snapshot = selector.load()
        selector.save({"format": "synthetic-unknown"}, expected_revision=snapshot.revision)
    elif damage == "unsafe-root":
        (root / "unexpected.json").write_bytes(b"synthetic")
    before = _registry_bytes(root)
    assert registry.inspect_selection() is condition
    assert _registry_bytes(root) == before
    if damage != "healthy":
        with pytest.raises(DataStoreError):
            registry.open_selected()
        assert _registry_bytes(root) == before
        with pytest.raises(DataStoreError):
            if damage == "structural":
                registry.review_missing_recovery(others[0])
            else:
                registry.review_corrupt_recovery(others[0])
        assert _registry_bytes(root) == before
    _assert_source(source, expected)


def test_authenticated_marker_does_not_inspect_or_validate_stage(tmp_path: Path) -> None:
    root, source, first, _, protector, expected = _reselection_fixture(tmp_path)
    registry = ProtectedProfileSelection(root, protector)
    stage = registry._stage(first)
    stage.path.write_bytes(b"synthetic-stage-damage")
    before = _registry_bytes(root)
    assert registry.inspect_selection() is SelectionCondition.AUTHENTICATED_MARKER
    assert _registry_bytes(root) == before
    with pytest.raises(DataStoreError):
        registry.open_selected()
    assert _registry_bytes(root) == before
    _assert_source(source, expected)


def test_history_diagnosis_recognizes_evidence_without_slots_or_lock(tmp_path: Path) -> None:
    root = tmp_path / "registry"
    (root / SLOTS_DIRECTORY).mkdir(parents=True)
    directory = root / RECOVERY_DIRECTORY
    directory.mkdir()
    raw = b"TTPS\x01"
    (directory / (hashlib.sha256(raw).hexdigest() + ".ttstate")).write_bytes(raw)
    registry = ProtectedProfileSelection(root, TestOnlyProtector())
    before = _registry_bytes(root)
    assert registry.inspect_selection() is SelectionCondition.HISTORY_AMBIGUOUS
    with pytest.raises(DataStoreError):
        registry.stage_fresh_initial(uuid4(), confirmed=True)
    assert _registry_bytes(root) == before


def test_existing_only_lock_does_not_recreate_missing_history(tmp_path: Path) -> None:
    path = tmp_path / "profile.ttstate"
    store = ProtectedStateStore(path, TestOnlyProtector())
    store.create({"synthetic": True})
    before = path.read_bytes()
    store.lock_path.unlink()
    with pytest.raises(DataStoreError):
        store.load(existing_lock_only=True)
    assert not store.lock_path.exists()
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("condition", "route"),
    [
        (
            SelectionCondition.EMPTY_WITHOUT_HISTORY_EVIDENCE,
            ProtectedStartupRoute.REVIEW_NEW_SETUP,
        ),
        (SelectionCondition.MISSING_WITH_LOCK, ProtectedStartupRoute.REVIEW_MISSING_SELECTION),
        (SelectionCondition.STRUCTURAL_DAMAGE, ProtectedStartupRoute.REVIEW_STRUCTURAL_DAMAGE),
        (SelectionCondition.HISTORY_AMBIGUOUS, ProtectedStartupRoute.BLOCKED),
        (SelectionCondition.UNRECOGNIZED_FORMAT, ProtectedStartupRoute.BLOCKED),
        (SelectionCondition.AUTHENTICATION_OR_KEY_FAILURE, ProtectedStartupRoute.BLOCKED),
        (SelectionCondition.AUTHENTICATED_INVALID_MARKER, ProtectedStartupRoute.BLOCKED),
        (SelectionCondition.UNAVAILABLE, ProtectedStartupRoute.BLOCKED),
    ],
)
def test_protected_startup_routes_never_open_without_authenticated_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    condition: SelectionCondition, route: ProtectedStartupRoute,
) -> None:
    root = tmp_path / "registry"
    (root / SLOTS_DIRECTORY).mkdir(parents=True)
    selection = ProtectedProfileSelection(root, TestOnlyProtector())
    monkeypatch.setattr(selection, "inspect_selection", lambda: condition)

    def unexpected_open() -> ProtectedApplicationRepository:
        pytest.fail("A protected stage must not open for this condition.")

    monkeypatch.setattr(selection, "open_selected", unexpected_open)
    before = _registry_bytes(root)
    result = prepare_protected_startup(selection)
    assert result.route is route
    assert result.condition is condition
    assert result.repository is None
    assert _registry_bytes(root) == before


def test_protected_startup_opens_exact_ready_profile_without_initializing_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Sparse legacy fixtures get default timestamps on each normalization.
    # Hold the clock constant so equality does not depend on runner speed.
    monkeypatch.setattr("core.repository.utc_now_iso", lambda: "2026-01-01T00:00:00Z")
    root, source, first, _, protector, expected = _reselection_fixture(tmp_path)
    selection = ProtectedProfileSelection(root, protector)

    def unexpected_service(*args: object, **kwargs: object) -> None:
        pytest.fail("Startup preparation must not initialize a service.")

    monkeypatch.setattr(AppService, "__init__", unexpected_service)
    before = _registry_bytes(root)
    result = prepare_protected_startup(selection)
    assert result.route is ProtectedStartupRoute.READY
    assert result.condition is SelectionCondition.AUTHENTICATED_MARKER
    assert result.repository is not None
    assert result.repository.load() == selection.open_selected().load()
    selected_stage = selection._stage(first).load()
    assert result.repository._profile_id == selected_stage.profile_id
    assert selected_stage.state["migration_complete"] is True
    assert "repository=" not in repr(result)
    assert _registry_bytes(root) == before
    _assert_source(source, expected)


@pytest.mark.parametrize("damage", ["state", "lock", "slot", "changed-selection"])
def test_protected_startup_refuses_unavailable_selected_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    root, source, first, _, protector, expected = _reselection_fixture(tmp_path)
    selection = ProtectedProfileSelection(root, protector)
    stage = selection._stage(first)
    if damage == "state":
        stage.path.write_bytes(b"synthetic-damaged-stage")
    elif damage == "lock":
        stage.lock_path.unlink()
    elif damage == "slot":
        stage.path.parent.rename(stage.path.parent.with_name(uuid4().hex))
    else:
        def changed_selection() -> ProtectedApplicationRepository:
            raise DataStoreError("synthetic-private-exception")
        monkeypatch.setattr(selection, "open_selected", changed_selection)
    before = _registry_bytes(root)
    result = prepare_protected_startup(selection)
    assert result.route is ProtectedStartupRoute.SELECTED_STAGE_UNAVAILABLE
    assert result.condition is SelectionCondition.AUTHENTICATED_MARKER
    assert result.repository is None
    assert "synthetic-private-exception" not in repr(result)
    assert _registry_bytes(root) == before
    _assert_source(source, expected)
