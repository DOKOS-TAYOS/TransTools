"""Explicit application adapter for isolated completed protected stages.

Not the default repository. Legacy reference remapping and activation remain separate.
"""

from __future__ import annotations

import hashlib
import json
import struct
import wave
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from core.active_profile_crypto import MAX_PLAINTEXT_BYTES
from core.legacy_profile_migration import (
    AUDIO_REFERENCE_PREFIX,
    MAX_MANAGED_FILES,
    check_logical_audio_references,
    validate_legacy_snapshot,
)
from core.privacy import InMemoryVoicePrivacyService
from core.protected_profile_backup import snapshot_completed_stage
from core.protected_state_store import ProtectedSnapshot, ProtectedStateStore
from core.repository import SCHEMA_VERSION, normalize_history, normalize_profile, split_state
from utils import DataStoreError

_PROFILE = "patient_profile.json"
_HISTORY = "patient_history.json"
_KEY = ".voice_metrics.key"


class _LoadedState(dict[str, Any]):
    """Bind the revision to this particular load, not to the adapter's last read."""

    def __init__(self, state: dict[str, Any], revision: str, owner: object) -> None:
        super().__init__(state)
        self.revision = revision
        self.owner = owner


def _documents(snapshot: ProtectedSnapshot) -> dict[str, str]:
    state = snapshot.state
    if (
        set(state) != {"format", "migration_complete", "documents", "audio"}
        or state["format"] != "legacy-snapshot-v1"
        or state["migration_complete"] is not True
        or not isinstance(state["documents"], dict)
        or not isinstance(state["audio"], dict)
    ):
        raise DataStoreError("A completed protected stage is required.")
    documents: dict[str, bytes] = {}
    for name, value in state["documents"].items():
        if not isinstance(name, str) or name.startswith("audio/") or not isinstance(value, str):
            raise DataStoreError("Invalid protected document catalog.")
        documents[name] = value.encode("utf-8")
    checked = validate_legacy_snapshot(documents)
    validate_application_documents(checked, state["audio"])
    return checked


def _audio_references(history: dict[str, Any]) -> list[tuple[Any, Any]]:
    """Keep existing references unchanged during ordinary application edits."""
    return [
        (row.get("id"), row["audio_saved_path"])
        for row in history["records"].get("voice", [])
        if row.get("audio_saved_path") is not None
    ]


def validate_application_documents(documents: dict[str, str], catalog: dict[str, Any]) -> None:
    """Reject future/unsupported schema versions and dangling protected references."""
    for name in (_PROFILE, _HISTORY):
        document = json.loads(documents[name])
        if "schema_version" in document and (
            type(document["schema_version"]) is not int
            or document["schema_version"] != SCHEMA_VERSION
        ):
            raise DataStoreError("Unsupported protected document version; preserve the stage.")
    check_logical_audio_references(documents, catalog)


def _check_update(documents: dict[str, str], catalog: dict[str, Any]) -> None:
    """Enforce the existing portable snapshot bounds after every update."""
    encoded = {name: value.encode("utf-8") for name, value in documents.items()}
    validate_legacy_snapshot(encoded)
    validate_application_documents(documents, catalog)
    if (
        len(documents) + len(catalog) > MAX_MANAGED_FILES
        or sum(len(value) for value in encoded.values())
        + sum(entry["bytes"] for entry in catalog.values()) > MAX_PLAINTEXT_BYTES
    ):
        raise DataStoreError("Protected logical snapshot exceeds the size or file-count limit.")


def validate_recorded_wav(data: bytes) -> None:
    """Accept bounded complete PCM WAV bytes, never a path or a temporary file."""
    if not isinstance(data, bytes) or len(data) > MAX_PLAINTEXT_BYTES:
        raise DataStoreError("Invalid or oversized protected recording.")
    try:
        with wave.open(BytesIO(data), "rb") as wav:
            frames = wav.getnframes()
            expected = frames * wav.getnchannels() * wav.getsampwidth()
            if (
                frames <= 0 or wav.getframerate() <= 0 or expected > len(data)
                or len(wav.readframes(frames)) != expected
            ):
                raise ValueError("Incomplete recording")
    except (wave.Error, EOFError, ValueError, OSError, struct.error) as exc:
        raise DataStoreError("Protected recording is not a complete PCM WAV.") from exc


class ProtectedApplicationRepository:
    """Read/write application records in an explicitly selected encrypted stage.

    Construction verifies the full completed-stage inventory with closed writers.
    No plaintext fallback, default profile lookup, legacy path resolution or activation.
    """

    def __init__(self, store: ProtectedStateStore) -> None:
        self._store = store
        initial = store.load()
        snapshot_completed_stage(store)
        if store.load() != initial:
            raise DataStoreError("Protected stage changed while opening.")
        self._profile_id = initial.profile_id
        self._key = _documents(initial)[_KEY]
        self._audio = deepcopy(initial.state["audio"])
        self._owner = object()
        self._requires_reopen = False
        self._session_closed = False
        self._session_registry: Path | None = None

    def _bind_registry_session(self, root: Path) -> None:
        """Only the registry's active-session entry supplies the whole registry root."""
        if self._session_closed or self._session_registry is not None:
            raise DataStoreError("Protected session cannot be rebound.")
        self._session_registry = root

    def _readable_export_session(self) -> tuple[Path, str]:
        """Authenticate the current revision; isolated stages cannot export this way."""
        if self._session_registry is None:
            raise DataStoreError("Readable export requires an active protected registry session.")
        snapshot, _ = self._open()
        return self._session_registry, snapshot.revision

    def _close_session(self) -> None:
        """Invalidate the adapter after its explicit activity lease ends."""
        self._session_closed = True

    def _open(self) -> tuple[ProtectedSnapshot, dict[str, str]]:
        if self._session_closed:
            raise DataStoreError("Protected session is closed.")
        if self._requires_reopen:
            raise DataStoreError("Protected recording must be inspected; reopen the stage.")
        snapshot = self._store.load()
        documents = _documents(snapshot)
        if (
            snapshot.profile_id != self._profile_id
            or documents[_KEY] != self._key
            or snapshot.state["audio"] != self._audio
        ):
            raise DataStoreError("Protected profile, key or audio catalog changed; reopen.")
        return snapshot, documents

    def voice_privacy(self) -> InMemoryVoicePrivacyService:
        """Create a metric cipher bound to this stage, without a key file."""
        self._open()
        return InMemoryVoicePrivacyService(self._key.encode("utf-8"))

    def load(self) -> dict[str, Any]:
        snapshot, documents = self._open()
        profile = normalize_profile(json.loads(documents[_PROFILE]))
        history = normalize_history(json.loads(documents[_HISTORY]))
        return _LoadedState(
            {**profile, "records": history["records"]}, snapshot.revision, self._owner
        )

    def save(self, state: dict[str, Any]) -> None:
        if not isinstance(state, _LoadedState) or state.owner is not self._owner:
            raise DataStoreError("Save requires a state loaded by this protected repository.")
        snapshot, documents = self._open()
        if snapshot.revision != state.revision:
            raise DataStoreError("Protected state changed; reload before editing.")
        original_profile: dict[str, Any] = json.loads(documents[_PROFILE])
        original_history: dict[str, Any] = json.loads(documents[_HISTORY])
        profile, history = split_state(state)
        try:
            if _audio_references(original_history) != _audio_references(history):
                raise DataStoreError("Audio reference updates are not supported in this stage.")
            # Keep unrelated top-level fields, historical optional documents and the voice key.
            documents[_PROFILE] = json.dumps(
                {**original_profile, **profile}, ensure_ascii=False, allow_nan=False, indent=2
            )
            documents[_HISTORY] = json.dumps(
                {**original_history, **history}, ensure_ascii=False, allow_nan=False, indent=2
            )
            _check_update(documents, self._audio)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            raise DataStoreError("Invalid protected application update.") from exc
        self._store.save(
            {**snapshot.state, "documents": documents}, expected_revision=snapshot.revision
        )
        # The loaded input is deliberately single-use; reload for a second edit.

    def append_recording(self, wav: bytes, voice_record: dict[str, Any] | None = None) -> str:
        """Commit a WAV, optionally with its associated voice record, as one operation.

        An audio-only choice does not rewrite either document. Logical references
        survive portable restoration, which generates new local audio object UUIDs.
        """
        validate_recorded_wav(wav)
        snapshot, documents = self._open()
        object_id = uuid4()
        name = f"audio/recording_{uuid4().hex}.wav"
        reference = AUDIO_REFERENCE_PREFIX + name
        catalog: dict[str, Any] = deepcopy(self._audio)
        if name.casefold() in {item.casefold() for item in catalog}:
            raise DataStoreError("Protected recording name already exists.")
        catalog[name] = {
            "id": object_id.hex,
            "bytes": len(wav),
            "sha256": hashlib.sha256(wav).hexdigest(),
        }
        if voice_record is not None:
            history = json.loads(documents[_HISTORY])
            records = history["records"].setdefault("voice", [])
            records.append({**voice_record, "audio_saved_path": reference})
            try:
                documents[_HISTORY] = json.dumps(
                    history, ensure_ascii=False, allow_nan=False, indent=2
                )
            except (TypeError, ValueError, RecursionError) as exc:
                raise DataStoreError("Invalid protected voice update.") from exc
        _check_update(documents, catalog)
        try:
            self._store.save_with_audio(
                {**snapshot.state, "documents": documents, "audio": catalog},
                object_id,
                wav,
                expected_revision=snapshot.revision,
            )
        except BaseException:
            self._requires_reopen = True
            raise
        self._audio = catalog
        return reference

    def list_audio_references(self) -> list[str]:
        """List logical managed audio references, including audio-only recordings."""
        self._open()
        return [AUDIO_REFERENCE_PREFIX + name for name in sorted(self._audio)]

    def read_recording(self, reference: str) -> bytes:
        """Read a managed logical reference in memory; never interpret it as a path."""
        if not isinstance(reference, str) or not reference.startswith(AUDIO_REFERENCE_PREFIX):
            raise DataStoreError("A protected audio reference is required.")
        snapshot, _ = self._open()
        name = reference[len(AUDIO_REFERENCE_PREFIX):]
        if name not in self._audio:
            raise DataStoreError("Protected recording is unavailable.")
        entry = self._audio[name]
        data = self._store.read_audio(UUID(hex=entry["id"]), expected_revision=snapshot.revision)
        if (
            len(data) != entry["bytes"]
            or hashlib.sha256(data).hexdigest() != entry["sha256"]
        ):
            raise DataStoreError("Protected recording differs from its catalog.")
        return data
