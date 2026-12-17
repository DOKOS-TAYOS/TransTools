"""Explicit non-destructive staging of one closed legacy profile.

No AppService integration, activation, deletion or portable backup is performed.
The source stays untouched. Incomplete staging directories are not active profiles.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken

from core.active_profile_crypto import MAX_PLAINTEXT_BYTES
from core.protected_state_store import ProfileKeyProtector, ProtectedSnapshot, ProtectedStateStore
from utils import DataStoreError

_REQUIRED = ("patient_profile.json", "patient_history.json", ".voice_metrics.key")
_LEGACY = "trans_tools_data.json"
MAX_MANAGED_FILES = 4000
AUDIO_REFERENCE_PREFIX = "ttaudio:"
_SAFE_AUDIO = re.compile(r"[A-Za-z0-9_.-]{1,120}\.wav\Z", re.IGNORECASE)
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)
}


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink() or path.is_junction()


def _read_file(path: Path, limit: int) -> bytes:
    if path.is_symlink() or path.is_junction() or not path.is_file():
        raise DataStoreError("Legacy profile contains a missing or unsafe managed file.")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise DataStoreError("Legacy profile exceeds the 128 MiB migration limit.")
    return data


def valid_managed_name(name: str) -> bool:
    """Strict logical names supported by migration and the new portable format."""
    if name in _REQUIRED or name == _LEGACY:
        return True
    parts = name.split("/")
    return (
        len(parts) == 2
        and parts[0] == "audio"
        and bool(_SAFE_AUDIO.fullmatch(parts[1]))
        and parts[1].split(".")[0].upper() not in _RESERVED
    )


def _snapshot(source: Path) -> dict[str, bytes]:
    if source.is_symlink() or source.is_junction() or not source.is_dir():
        raise DataStoreError("Legacy profile directory is not available.")
    items: list[str] = list(_REQUIRED)
    if _exists(source / _LEGACY):
        items.append(_LEGACY)
    audio = source / "audio"
    if _exists(audio):
        if audio.is_symlink() or audio.is_junction() or not audio.is_dir():
            raise DataStoreError("Unsafe legacy audio directory.")
        for path in audio.iterdir():
            if not valid_managed_name("audio/" + path.name):
                raise DataStoreError("Unsupported legacy audio filename; preserve the source.")
            items.append("audio/" + path.name)
            if len(items) > MAX_MANAGED_FILES:
                raise DataStoreError("Legacy profile has too many managed files.")
    if len({name.casefold() for name in items}) != len(items):
        raise DataStoreError("Legacy profile has conflicting managed filenames.")
    result: dict[str, bytes] = {}
    remaining = MAX_PLAINTEXT_BYTES
    for name in sorted(items):
        data = _read_file(source / name, remaining)
        result[name] = data
        remaining -= len(data)
    return result


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise ValueError("Non-finite JSON constant")


def _parse_object(text: str) -> dict[str, Any]:
    value = json.loads(text, object_pairs_hook=_object, parse_constant=_reject_constant)
    if not isinstance(value, dict):
        raise ValueError("Expected object")
    return value


def validate_legacy_snapshot(snapshot: dict[str, bytes]) -> dict[str, str]:
    """Validate bounded logical names, documents and tone tokens without disk writes."""
    if (
        len(snapshot) > MAX_MANAGED_FILES
        or not set(_REQUIRED).issubset(snapshot)
        or any(not isinstance(name, str) or not valid_managed_name(name)
               or not isinstance(data, bytes) for name, data in snapshot.items())
        or len({name.casefold() for name in snapshot}) != len(snapshot)
        or sum(len(data) for data in snapshot.values()) > MAX_PLAINTEXT_BYTES
    ):
        raise DataStoreError("Invalid or oversized legacy snapshot.")
    try:
        docs = {name: data.decode("utf-8") for name, data in snapshot.items()
                if not name.startswith("audio/")}
        _parse_object(docs["patient_profile.json"])
        history = _parse_object(docs["patient_history.json"])
        if _LEGACY in docs:
            _parse_object(docs[_LEGACY])
        cipher = Fernet(snapshot[".voice_metrics.key"].strip())
        records = history.get("records")
        if not isinstance(records, dict):
            raise ValueError("Invalid history")
        voice = records.get("voice", [])
        if not isinstance(voice, list):
            raise ValueError("Invalid voice records")
        for row in voice:
            if not isinstance(row, dict):
                raise ValueError("Invalid voice row")
            token = row.get("tone_encrypted")
            if token is not None and token != "":
                if not isinstance(token, str):
                    raise ValueError("Invalid tone token")
                _parse_object(cipher.decrypt(token.encode("utf-8")).decode("utf-8"))
        return docs
    except (ValueError, UnicodeError, InvalidToken, RecursionError) as exc:
        # Do not log filenames, tokens, patient values or plaintext exceptions.
        raise DataStoreError(
            "Legacy documents or voice key are invalid; preserve the source."
        ) from exc


def check_logical_audio_references(
    documents: dict[str, str], audio_names: Iterable[str]
) -> None:
    """Check managed logical references; never resolve a historical filesystem path."""
    names = set(audio_names)
    history = _parse_object(documents["patient_history.json"])
    for row in history["records"].get("voice", []):
        reference = row.get("audio_saved_path")
        if reference is None:
            continue
        if not isinstance(reference, str):
            raise DataStoreError("Invalid voice audio reference.")
        if reference.startswith(AUDIO_REFERENCE_PREFIX):
            name = reference[len(AUDIO_REFERENCE_PREFIX):]
            if not name.startswith("audio/") or not valid_managed_name(name) or name not in names:
                raise DataStoreError("Unresolved protected audio reference.")


def _stage_snapshot(
    snapshot: dict[str, bytes],
    destination: Path,
    protector: ProfileKeyProtector,
    verify_source: Callable[[], None] | None = None,
) -> ProtectedSnapshot:
    """Encrypt a validated logical snapshot at an absent path, never replace."""
    documents = validate_legacy_snapshot(snapshot)
    check_logical_audio_references(documents, snapshot)
    try:
        destination = destination.expanduser().absolute()
        if _exists(destination):
            raise DataStoreError("Staging destination already exists.")
        destination = destination.parent.resolve(strict=True) / destination.name
        destination.mkdir(mode=0o700, exist_ok=False)
        store = ProtectedStateStore(destination / "profile.ttstate", protector)
        catalog: dict[str, dict[str, Any]] = {}
        state: dict[str, Any] = {
            "format": "legacy-snapshot-v1",
            "migration_complete": False,
            "documents": documents,
            "audio": catalog,
        }
        staged = store.create(state)
        for name, data in snapshot.items():
            if not name.startswith("audio/"):
                continue
            identity = uuid4()
            store.write_audio(identity, data, expected_revision=staged.revision)
            if store.read_audio(identity) != data:
                raise DataStoreError("Protected audio roundtrip was not lossless.")
            catalog[name] = {
                "id": identity.hex, "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        if verify_source is not None:
            verify_source()
        state["migration_complete"] = True
        completed = store.save(state, expected_revision=staged.revision)
        if store.load() != completed:
            raise DataStoreError("Protected migration verification failed.")
        return completed
    except OSError as exc:
        raise DataStoreError(
            "Legacy migration could not be completed; preserve the source."
        ) from exc


def stage_fresh_profile(
    destination: Path, protector: ProfileKeyProtector,
) -> ProtectedSnapshot:
    """Create a new inactive protected stage entirely from in-memory defaults.

    The same completed-stage format supports later selection and portable
    backup. No legacy source, existing key, history or plaintext files are read
    or created. The destination must be absent; failure never permits overwrite.
    """
    from core.repository import default_history_state, default_profile_state

    snapshot = {
        "patient_profile.json": json.dumps(
            default_profile_state(), ensure_ascii=False, allow_nan=False,
        ).encode("utf-8"),
        "patient_history.json": json.dumps(
            default_history_state(), ensure_ascii=False, allow_nan=False,
        ).encode("utf-8"),
        ".voice_metrics.key": Fernet.generate_key(),
    }
    return _stage_snapshot(snapshot, destination, protector)


def stage_authenticated_snapshot(
    snapshot: dict[str, bytes], destination: Path, protector: ProfileKeyProtector
) -> ProtectedSnapshot:
    """Stage an in-memory archive after its caller authenticates the envelope.

    Input is revalidated. No active-profile replacement or plaintext staging.
    """
    return _stage_snapshot(snapshot, destination, protector)


def stage_closed_legacy_profile(
    source: Path, destination: Path, protector: ProfileKeyProtector
) -> ProtectedSnapshot:
    """Stage an encrypted snapshot at an absent sibling/external directory.

    Caller must close the application and all other writers first. Two identical
    reads detect ordinary concurrent changes, not a fully atomic legacy snapshot.
    Failure after creating the destination leaves an incomplete encrypted stage;
    the caller must never treat its existence alone as success.
    """
    source = source.expanduser().absolute()
    destination = destination.expanduser().absolute()
    if source.is_symlink() or source.is_junction() or _exists(destination):
        raise DataStoreError("Source or staging destination is unsafe or already exists.")
    try:
        source = source.resolve(strict=True)
        parent = destination.parent.resolve(strict=True)
        destination = parent / destination.name
        if (
            _exists(destination)
            or destination.is_relative_to(source)
            or source.is_relative_to(destination)
        ):
            raise DataStoreError("Staging destination must be separate and absent.")
        snapshot = _snapshot(source)

        def verify_source() -> None:
            if _snapshot(source) != snapshot:
                raise DataStoreError("Legacy profile changed during migration; preserve source.")

        return _stage_snapshot(snapshot, destination, protector, verify_source)
    except OSError as exc:
        raise DataStoreError(
            "Legacy migration could not be completed; preserve the source."
        ) from exc
