"""Synthetic tests of explicit non-profile preferences and form validation."""

from __future__ import annotations

import json
import os
from pathlib import Path
from tkinter import Tk
from typing import Any
from unittest.mock import MagicMock

import pytest

from config.protected_preferences import (
    PREFERENCES_FILE,
    ProtectedPreferences,
    ProtectedPreferencesStore,
)
from frontend.ui_dialogs import protected_preferences_dialog as dialog
from utils import DataStoreError


def test_preferences_defaults_roundtrip_and_stale_refusal(tmp_path: Path) -> None:
    store = ProtectedPreferencesStore(tmp_path)
    baseline = store.load()
    assert baseline.preferences == ProtectedPreferences()
    assert not baseline.preferences.save_audio
    assert baseline.preferences.record_duration_sec == 5
    assert baseline.revision is None
    assert not store.path.exists()
    desired = ProtectedPreferences(
        language="en",
        theme_mode="light",
        font_size=20,
        save_audio=True,
        record_duration_sec=25,
    )
    saved = store.save(baseline, desired)
    assert saved.preferences == desired
    assert saved.revision is not None
    assert store.load() == saved
    assert set(json.loads(store.path.read_bytes())) == {
        "format",
        "language",
        "theme_mode",
        "font_size",
        "save_audio",
        "record_duration_sec",
    }
    before = store.path.read_bytes()
    with pytest.raises(DataStoreError, match="changed"):
        store.save(baseline, ProtectedPreferences())
    assert store.path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [tmp_path / PREFERENCES_FILE]


@pytest.mark.parametrize(
    "values",
    [
        {"language": "unknown"},
        {"theme_mode": "system"},
        {"font_size": True},
        {"font_size": 73},
        {"save_audio": "true"},
        {"record_duration_sec": 4},
        {"record_duration_sec": 61},
        {"record_duration_sec": 10.0},
    ],
)
def test_invalid_preference_values_refused(values: dict[str, Any]) -> None:
    with pytest.raises(DataStoreError):
        ProtectedPreferences(**values)


@pytest.mark.parametrize(
    "payload",
    [
        b"not-json",
        b" " * 4097,
        b'{"language":"es","language":"en"}',
        b'{"format":"foreign"}',
        b'{"format":"transtools-preferences-v1","FILE_OUTPUT_DIR":"synthetic"}',
    ],
)
def test_malformed_or_foreign_preferences_preserved(tmp_path: Path, payload: bytes) -> None:
    store = ProtectedPreferencesStore(tmp_path)
    expected = store.load()
    store.path.write_bytes(payload)
    with pytest.raises(DataStoreError):
        store.load()
    with pytest.raises(DataStoreError):
        store.save(expected, ProtectedPreferences())
    assert store.path.read_bytes() == payload
    assert list(tmp_path.iterdir()) == [store.path]


def test_atomic_replace_failure_preserves_previous_preferences(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ProtectedPreferencesStore(tmp_path)
    saved = store.save(store.load(), ProtectedPreferences())
    before = store.path.read_bytes()

    def refuse(*_args: object) -> None:
        raise OSError("synthetic-private-path")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(DataStoreError) as err:
        store.save(saved, ProtectedPreferences(language="en"))
    assert "synthetic-private-path" not in str(err.value)
    assert store.path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [store.path]


def test_missing_or_relative_directory_not_created(tmp_path: Path) -> None:
    missing = tmp_path / "not-created"
    for directory in (missing, Path("synthetic-relative-path")):
        with pytest.raises(DataStoreError):
            ProtectedPreferencesStore(directory).load()
    assert not missing.exists()


def test_linked_preferences_file_refused(tmp_path: Path) -> None:
    target = tmp_path / "synthetic-target"
    target.write_bytes(b"synthetic sentinel")
    store = ProtectedPreferencesStore(tmp_path)
    expected = store.load()
    try:
        store.path.symlink_to(target)
    except OSError:
        pytest.skip("Symlink creation unavailable in this test environment")
    with pytest.raises(DataStoreError):
        store.load()
    with pytest.raises(DataStoreError):
        store.save(expected, ProtectedPreferences())
    assert target.read_bytes() == b"synthetic sentinel"
    assert store.path.is_symlink()


def test_nonregular_preferences_file_refused(tmp_path: Path) -> None:
    store = ProtectedPreferencesStore(tmp_path)
    store.path.mkdir()
    with pytest.raises(DataStoreError):
        store.load()
    assert store.path.is_dir()


def test_protected_form_validates_without_clamping() -> None:
    assert dialog.build_protected_preferences(
        language="en",
        theme_mode="dark",
        font_size="18",
        save_audio=False,
        duration="12",
    ) == ProtectedPreferences(language="en", font_size=18, record_duration_sec=12)
    with pytest.raises(DataStoreError):
        dialog.build_protected_preferences(
            language="en",
            theme_mode="dark",
            font_size="999",
            save_audio=False,
            duration="12",
        )


def test_dialog_refuses_unavailable_store_before_creating_tk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = MagicMock(spec=Tk)
    store = MagicMock(spec=ProtectedPreferencesStore)
    store.load.side_effect = DataStoreError("synthetic-private-content")
    error = MagicMock()
    window = MagicMock()
    monkeypatch.setattr(dialog.messagebox, "showerror", error)
    monkeypatch.setattr(dialog, "Toplevel", window)
    assert not dialog.show_protected_preferences_dialog(parent, store)
    window.assert_not_called()
    store.save.assert_not_called()
    error.assert_called_once()
    assert "synthetic-private-content" not in repr(error.call_args)
