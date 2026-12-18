"""Exact filesystem inventory and removal for reviewed inactive encrypted stages.

The registry owns the activity lease and retirement marker. Only its confirmed
deletion path calls these helpers. Never walk arbitrary descendants or remove
an unexpected entry, link, junction, hard-linked file, or replaced object.
"""

from __future__ import annotations

import stat
from dataclasses import dataclass
from pathlib import Path

from core.protected_state_store import AudioObjectInfo, ProtectedStateStore
from utils import DataStoreError


@dataclass(frozen=True)
class DeletionEntry:
    """Local identity and relevant attributes of one allowlisted entry."""

    relative: str
    directory: bool
    device: int
    inode: int
    size: int
    modified_ns: int


def _entry(root: Path, relative: str, *, directory: bool) -> DeletionEntry:
    info = (root / relative).lstat()
    if (
        getattr(info, "st_file_attributes", 0) & 0x400
        or (directory and not stat.S_ISDIR(info.st_mode))
        or (not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))
    ):
        raise DataStoreError("Unsafe protected deletion entry; preserve it for review.")
    # Directory size/mtime can change as the approved children are removed.
    return DeletionEntry(
        relative, directory, info.st_dev, info.st_ino,
        0 if directory else info.st_size, 0 if directory else info.st_mtime_ns,
    )


def review_deletion_entries(
    store: ProtectedStateStore, inventory: tuple[AudioObjectInfo, ...],
) -> tuple[DeletionEntry, ...]:
    """Require only the exact state, historical lock and canonical audio objects."""
    root = store.path.parent
    audio_name = store.path.name + ".audio"
    audio_dir = root / audio_name
    expected_names = {store.path.name, store.lock_path.name}
    expected_audio = {row.object_id.hex + ".ttaudio" for row in inventory}
    entries = [_entry(root, ".", directory=True)]
    if audio_dir.exists() or audio_dir.is_symlink() or audio_dir.is_junction():
        expected_names.add(audio_name)
        entries.append(_entry(root, audio_name, directory=True))
        if {path.name for path in audio_dir.iterdir()} != expected_audio:
            raise DataStoreError("Protected deletion audio inventory differs; inspect it again.")
        entries.extend(
            _entry(root, f"{audio_name}/{name}", directory=False)
            for name in sorted(expected_audio)
        )
    elif expected_audio:
        raise DataStoreError("Protected deletion audio directory is missing.")
    if {path.name for path in root.iterdir()} != expected_names:
        raise DataStoreError("Unexpected protected slot entries; preserve them for review.")
    entries.extend(
        _entry(root, name, directory=False)
        for name in (store.path.name, store.lock_path.name)
    )
    return tuple(entries)


def _require_entry(root: Path, reviewed: DeletionEntry) -> Path:
    if _entry(root, reviewed.relative, directory=reviewed.directory) != reviewed:
        raise DataStoreError("Protected deletion entry changed; preserve it for review.")
    return root / reviewed.relative


def remove_reviewed_payload(
    store: ProtectedStateStore, entries: tuple[DeletionEntry, ...],
) -> None:
    """Remove only reviewed audio/state under the target stage lock, after retirement."""
    root = store.path.parent
    by_name = {entry.relative: entry for entry in entries}
    audio_name = store.path.name + ".audio"
    for entry in entries:
        if not entry.directory and entry.relative.startswith(audio_name + "/"):
            _require_entry(root, by_name["."])
            _require_entry(root, by_name[audio_name])
            _require_entry(root, entry).unlink()
    if audio_name in by_name:
        _require_entry(root, by_name["."])
        _require_entry(root, by_name[audio_name]).rmdir()
    _require_entry(root, by_name["."])
    _require_entry(root, by_name[store.path.name]).unlink()


def finish_reviewed_deletion(
    store: ProtectedStateStore, entries: tuple[DeletionEntry, ...],
) -> None:
    """Remove historical target lock only after releasing its OS lock, then rmdir."""
    root = store.path.parent
    by_name = {entry.relative: entry for entry in entries}
    _require_entry(root, by_name["."])
    if {path.name for path in root.iterdir()} != {store.lock_path.name}:
        raise DataStoreError("Unexpected remaining slot entries; preserve them for review.")
    _require_entry(root, by_name[store.lock_path.name]).unlink()
    _require_entry(root, by_name["."]).rmdir()
