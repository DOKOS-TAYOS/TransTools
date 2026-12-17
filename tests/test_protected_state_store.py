"""Exercise the inactive protected state store with synthetic records only."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core import protected_backup
from core.active_profile_crypto import WindowsUserKeyProtector
from core.legacy_profile_migration import stage_closed_legacy_profile
from core.privacy import VoicePrivacyService
from core.protected_profile_backup import (
    export_completed_stage,
    restore_to_new_stage,
    snapshot_completed_stage,
)
from core.protected_repository import ProtectedApplicationRepository
from core.protected_state_store import ProtectedStateStore
from core.service import AppService
from core.types import VoiceAnalysisResult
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
