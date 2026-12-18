"""Inactive portable recovery of completed protected legacy-snapshot stages.

The archive contains logical documents/audio, not a DPAPI blob or original
local encryption key. Restore always creates a new separately protected stage.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import UUID

from core.active_profile_crypto import MAX_PLAINTEXT_BYTES
from core.legacy_profile_migration import (
    MAX_MANAGED_FILES,
    check_logical_audio_references,
    stage_authenticated_snapshot,
    valid_managed_name,
    validate_legacy_snapshot,
)
from core.protected_backup import (
    decode_portable_archive,
    make_portable_archive,
    read_portable_archive,
)
from core.protected_state_store import (
    ProfileKeyProtector,
    ProtectedSnapshot,
    ProtectedStateStore,
    publish_new_ciphertext,
)
from utils import DataStoreError


def _check_audio_inventory(store: ProtectedStateStore, expected: set[str]) -> None:
    folder = store.path.with_name(store.path.name + ".audio")
    if folder.is_symlink() or folder.is_junction():
        raise DataStoreError("Unsafe protected audio directory.")
    if not folder.exists():
        if expected:
            raise DataStoreError("Protected audio directory is missing.")
        return
    if not folder.is_dir():
        raise DataStoreError("Unsafe protected audio directory.")
    observed: set[str] = set()
    for entry in folder.iterdir():
        if entry.is_symlink() or entry.is_junction() or not entry.is_file():
            raise DataStoreError("Unexpected protected audio directory entry.")
        if entry.name not in expected:
            raise DataStoreError("Unreferenced protected audio; review before backup.")
        observed.add(entry.name)
    if observed != expected:
        raise DataStoreError("Protected audio inventory differs from the catalog.")


def validated_stage_catalog(
    snapshot: ProtectedSnapshot,
) -> tuple[dict[str, bytes], dict[str, UUID]]:
    """Validate the completed stage's authenticated logical documents and catalog."""
    # The caller separately authenticates every physical audio object.
    try:
        state = snapshot.state
        if (
            set(state) != {"format", "migration_complete", "documents", "audio"}
            or state["format"] != "legacy-snapshot-v1"
            or state["migration_complete"] is not True
            or not isinstance(state["documents"], dict)
            or not isinstance(state["audio"], dict)
        ):
            raise DataStoreError("Only completed legacy-snapshot stages can be backed up.")
        documents, audio = state["documents"], state["audio"]
        if len(documents) + len(audio) > MAX_MANAGED_FILES:
            raise DataStoreError("Protected stage has too many managed files.")
        contents: dict[str, bytes] = {}
        for name, value in documents.items():
            if (
                not isinstance(name, str) or not valid_managed_name(name)
                or name.startswith("audio/") or not isinstance(value, str)
            ):
                raise DataStoreError("Invalid protected document catalog.")
            contents[name] = value.encode("utf-8")
        checked = validate_legacy_snapshot(contents)
        check_logical_audio_references(checked, audio)
        remaining = MAX_PLAINTEXT_BYTES - sum(len(value) for value in contents.values())
        identities: dict[str, UUID] = {}
        expected: set[str] = set()
        for name, entry in audio.items():
            if (
                not isinstance(name, str) or not name.startswith("audio/")
                or not valid_managed_name(name) or not isinstance(entry, dict)
                or set(entry) != {"id", "bytes", "sha256"}
                or not isinstance(entry["id"], str)
                or type(entry["bytes"]) is not int or not 0 <= entry["bytes"] <= remaining
                or not isinstance(entry["sha256"], str)
                or len(entry["sha256"]) != 64
            ):
                raise DataStoreError("Invalid protected audio catalog.")
            identity = UUID(hex=entry["id"])
            filename = identity.hex + ".ttaudio"
            if identity.hex != entry["id"] or filename in expected:
                raise DataStoreError("Invalid or duplicate protected audio identity.")
            expected.add(filename)
            identities[name] = identity
            remaining -= entry["bytes"]
        if len({name.casefold() for name in identities}) != len(identities):
            raise DataStoreError("Conflicting protected audio names.")
        return contents, identities
    except (ValueError, UnicodeError) as exc:
        raise DataStoreError("Protected stage catalog could not be verified.") from exc


def snapshot_completed_stage(
    store: ProtectedStateStore, *, expected_revision: str | None = None,
) -> dict[str, bytes]:
    """Collect and verify the logical contents of an inactive completed stage.

    Close all writers first. Detect ordinary concurrent state/catalog changes.
    Refuse incomplete or unknown state formats and uncatalogued audio objects.
    """
    try:
        initial = store.load()
        if expected_revision is not None and initial.revision != expected_revision:
            raise DataStoreError("Protected stage changed; inspect it again.")
        contents, identities = validated_stage_catalog(initial)
        audio = initial.state["audio"]
        expected = {identity.hex + ".ttaudio" for identity in identities.values()}
        _check_audio_inventory(store, expected)
        for name, identity in identities.items():
            data = store.read_audio(identity, expected_revision=initial.revision)
            if (
                len(data) != audio[name]["bytes"]
                or hashlib.sha256(data).hexdigest() != audio[name]["sha256"]
            ):
                raise DataStoreError("Protected audio does not match the catalog.")
            contents[name] = data
        _check_audio_inventory(store, expected)
        if store.load() != initial:
            raise DataStoreError("Protected stage changed during backup; retry when closed.")
        validate_legacy_snapshot(contents)
        return contents
    except (OSError, ValueError, UnicodeError) as exc:
        raise DataStoreError("Protected stage could not be verified.") from exc


def _prepare_backup_envelope(
    store: ProtectedStateStore, password: str, *, expected_revision: str | None = None,
) -> bytes:
    """Prepare a verified encrypted archive for an exact logical snapshot."""
    contents = snapshot_completed_stage(store, expected_revision=expected_revision)
    envelope = make_portable_archive(contents, password)
    if decode_portable_archive(envelope, password) != contents:
        raise DataStoreError("Portable backup verification failed.")
    return envelope


def _publish_backup_envelope(destination: Path, envelope: bytes) -> Path:
    """Publish prepared ciphertext without replacing an existing destination."""
    publish_new_ciphertext(destination, envelope)
    with destination.open("rb") as stream:
        if stream.read(len(envelope) + 1) != envelope:
            raise DataStoreError("Published backup differs; preserve the stage and backup.")
    return destination


def export_completed_stage(
    store: ProtectedStateStore, destination: Path, password: str
) -> Path:
    """Publish a verified password-encrypted v2 backup at a new explicit path."""
    try:
        destination = destination.expanduser().absolute()
        if destination.exists() or destination.is_symlink() or destination.is_junction():
            raise DataStoreError("Backup destination already exists.")
        destination = destination.parent.resolve(strict=True) / destination.name
        if destination.is_relative_to(store.path.parent.resolve(strict=True)):
            raise DataStoreError("Backup destination must be outside the protected stage.")
        envelope = _prepare_backup_envelope(store, password)
        return _publish_backup_envelope(destination, envelope)
    except OSError as exc:
        raise DataStoreError("Portable backup could not be published.") from exc


def restore_to_new_stage(
    backup: Path, destination: Path, password: str, protector: ProfileKeyProtector
) -> ProtectedSnapshot:
    """Authenticate v1/v2 archive, then encrypt directly for the new local key.

    Existing stages or active profiles are never replaced. V1 archives with
    audio names outside the supported migration format fail closed.
    """
    try:
        contents = read_portable_archive(backup.expanduser(), password)
        return stage_authenticated_snapshot(contents, destination, protector)
    except OSError as exc:
        raise DataStoreError("Portable backup could not be restored.") from exc
