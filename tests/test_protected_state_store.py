"""Exercise the inactive protected state store with synthetic records only."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core.active_profile_crypto import WindowsUserKeyProtector
from core.legacy_profile_migration import stage_closed_legacy_profile
from core.protected_state_store import ProtectedStateStore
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
