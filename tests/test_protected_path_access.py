"""Fault injection for Python 3.14 pathlib's silent false on access errors."""

import os
from pathlib import Path
from typing import Any

import pytest

from core.legacy_profile_migration import _exists
from core.protected_profile_backup import _check_audio_inventory
from core.protected_profile_selection import (
    RECOVERY_DIRECTORY,
    SLOTS_DIRECTORY,
    ProtectedProfileSelection,
    SelectionCondition,
)
from core.protected_state_store import ProtectedStateStore, _check_path
from utils import DataStoreError


class _UnusedProtector:
    def wrap(self, key: bytes) -> bytes:
        raise AssertionError("Unexpected key wrapping")

    def unwrap(self, wrapped: bytes) -> bytes:
        raise AssertionError("Unexpected key unwrapping")


def _deny_metadata(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    original_stat = Path.stat
    original_lstat = Path.lstat

    def denied_stat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if self == target:
            raise PermissionError("synthetic metadata access denial")
        return original_stat(self, *args, **kwargs)

    def denied_lstat(self: Path) -> os.stat_result:
        if self == target:
            raise PermissionError("synthetic metadata access denial")
        return original_lstat(self)

    monkeypatch.setattr(Path, "stat", denied_stat)
    # Python 3.14 uses os.lstat directly instead of delegating to Path.stat.
    monkeypatch.setattr(Path, "lstat", denied_lstat)
    # Emulate the CPython 3.14 predicate behavior on the current 3.12 test host.
    for name in ("exists", "is_symlink", "is_junction", "is_file", "is_dir"):
        method = getattr(Path, name)

        def predicate(self: Path, *args: Any, _method: Any = method, **kwargs: Any) -> bool:
            if self == target:
                return False
            return _method(self, *args, **kwargs)

        monkeypatch.setattr(Path, name, predicate)


def test_inaccessible_optional_legacy_file_is_not_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "audio"
    path.mkdir()
    _deny_metadata(monkeypatch, path)
    with pytest.raises(DataStoreError):
        _exists(path)


def test_inaccessible_state_path_is_not_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "profile.ttstate"
    path.touch()
    _deny_metadata(monkeypatch, path)
    with pytest.raises(DataStoreError):
        _check_path(path)


def test_inaccessible_audio_inventory_is_not_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ProtectedStateStore(tmp_path / "profile.ttstate", _UnusedProtector())
    audio = store.path.with_name(store.path.name + ".audio")
    audio.mkdir()
    _deny_metadata(monkeypatch, audio)
    with pytest.raises(DataStoreError):
        _check_audio_inventory(store, set())
    with pytest.raises(DataStoreError):
        store._inspect_audio_inventory(b"unused")


def test_inaccessible_recovery_history_blocks_new_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / SLOTS_DIRECTORY).mkdir()
    evidence = tmp_path / RECOVERY_DIRECTORY
    evidence.mkdir()
    registry = ProtectedProfileSelection(tmp_path, _UnusedProtector())
    _deny_metadata(monkeypatch, evidence)
    assert registry.inspect_selection() is SelectionCondition.UNAVAILABLE
