"""Exercise the inactive protected state store with synthetic records only."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core.active_profile_crypto import WindowsUserKeyProtector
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
