"""Explicit non-profile preferences for a future protected application entry.

No legacy .env reads/writes, profile registry creation, startup activation or
environment mutation here. The caller chooses and creates a dedicated user
preferences directory outside the installation and protected profile registry.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from config.constants import SUPPORTED_LANGUAGE_CODES
from utils import DataStoreError

PREFERENCES_FILE = "protected-preferences.json"
_FORMAT = "transtools-preferences-v1"
_MAX_BYTES = 4096
_REPARSE_POINT = 0x400
_FIELDS = {"language", "theme_mode", "font_size", "save_audio", "record_duration_sec"}


@dataclass(frozen=True)
class ProtectedPreferences:
    """Only non-profile UI and recording defaults; consent remains per recording."""

    language: str = "es"
    theme_mode: str = "dark"
    font_size: int = 16
    save_audio: bool = False
    record_duration_sec: int = 5

    def __post_init__(self) -> None:
        if (
            type(self.language) is not str
            or self.language not in SUPPORTED_LANGUAGE_CODES
            or type(self.theme_mode) is not str
            or self.theme_mode not in ("dark", "light")
            or type(self.font_size) is not int
            or not 8 <= self.font_size <= 72
            or type(self.save_audio) is not bool
            or type(self.record_duration_sec) is not int
            or not 5 <= self.record_duration_sec <= 60
        ):
            raise DataStoreError("Invalid protected application preferences.")


@dataclass(frozen=True)
class PreferenceSnapshot:
    preferences: ProtectedPreferences
    revision: str | None


def _is_reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


def _require_directory(directory: Path) -> None:
    if not directory.is_absolute() or ".." in directory.parts:
        raise DataStoreError("Unsafe application preferences directory.")
    for path in (*reversed(directory.parents), directory):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_reparse(info):
            raise DataStoreError("Unsafe application preferences directory.")


def _require_regular_file(info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or _is_reparse(info) or info.st_nlink != 1:
        raise DataStoreError("Unsafe application preferences file.")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate key")
        value[key] = item
    return value


def _decode(data: bytes) -> ProtectedPreferences:
    try:
        if len(data) > _MAX_BYTES:
            raise ValueError("Too large")
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
        if (
            not isinstance(value, dict)
            or set(value) != {*_FIELDS, "format"}
            or value.pop("format") != _FORMAT
        ):
            raise ValueError("Invalid preferences schema")
        return ProtectedPreferences(**value)
    except (ValueError, TypeError, RecursionError):
        raise DataStoreError("Invalid protected application preferences.") from None


class ProtectedPreferencesStore:
    """Fixed-name, bounded JSON file with atomic replacement and stale check.

    Caller must serialize application preference edits (e.g. the future
    protected-session UI gate). This is not a security boundary or lock against
    a malicious same-account process, nor an authenticated profile store.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    @property
    def path(self) -> Path:
        return self.directory / PREFERENCES_FILE

    def load(self) -> PreferenceSnapshot:
        """Missing file in an existing safe directory yields unsaved defaults."""
        try:
            _require_directory(self.directory)
            try:
                info = self.path.lstat()
            except FileNotFoundError:
                return PreferenceSnapshot(ProtectedPreferences(), None)
            _require_regular_file(info)
            with self.path.open("rb") as stream:
                opened = os.fstat(stream.fileno())
                _require_regular_file(opened)
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise DataStoreError("Application preferences changed; inspect again.")
                data = stream.read(_MAX_BYTES + 1)
            return PreferenceSnapshot(_decode(data), hashlib.sha256(data).hexdigest())
        except OSError:
            raise DataStoreError("Application preferences could not be read.") from None

    def save(
        self,
        expected: PreferenceSnapshot,
        preferences: ProtectedPreferences,
    ) -> PreferenceSnapshot:
        """Save exactly the allowlisted preferences, refusing stale/invalid state."""
        if type(preferences) is not ProtectedPreferences:
            raise DataStoreError("Invalid protected application preferences.")
        if self.load() != expected:
            raise DataStoreError("Application preferences changed; inspect again.")
        data = (json.dumps({"format": _FORMAT, **asdict(preferences)}, indent=2) + "\n").encode()
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.directory,
                prefix=".preferences-",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temp_path = Path(stream.name)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if self.load() != expected:
                raise DataStoreError("Application preferences changed; inspect again.")
            os.replace(temp_path, self.path)
            temp_path = None
            saved = self.load()
            if saved != PreferenceSnapshot(preferences, hashlib.sha256(data).hexdigest()):
                raise DataStoreError("Application preferences could not be verified.")
            return saved
        except OSError:
            raise DataStoreError("Application preferences could not be saved.") from None
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass  # Only this attempt's non-sensitive temporary file.
