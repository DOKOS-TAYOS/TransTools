"""Explicit application adapter for isolated completed protected stages.

Not the default repository. Audio attachment mutation and activation are not supported.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

from core.active_profile_crypto import MAX_PLAINTEXT_BYTES
from core.legacy_profile_migration import validate_legacy_snapshot
from core.privacy import InMemoryVoicePrivacyService
from core.protected_profile_backup import snapshot_completed_stage
from core.protected_state_store import ProtectedSnapshot, ProtectedStateStore
from core.repository import normalize_history, normalize_profile, split_state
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
    return validate_legacy_snapshot(documents)


def _audio_references(history: dict[str, Any]) -> list[tuple[Any, Any]]:
    """Preserve existing references exactly until the audio transaction is integrated."""
    return [
        (row.get("id"), row["audio_saved_path"])
        for row in history["records"].get("voice", [])
        if row.get("audio_saved_path") is not None
    ]


class ProtectedApplicationRepository:
    """Read/write application records in an explicitly selected encrypted stage.

    Construction verifies the full completed-stage inventory with closed writers.
    No plaintext fallback, default profile lookup, audio path resolution or activation.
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

    def _open(self) -> tuple[ProtectedSnapshot, dict[str, str]]:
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
            encoded = {name: value.encode("utf-8") for name, value in documents.items()}
            validate_legacy_snapshot(encoded)
            if (
                sum(len(value) for value in encoded.values())
                + sum(entry["bytes"] for entry in self._audio.values())
                > MAX_PLAINTEXT_BYTES
            ):
                raise DataStoreError("Protected logical snapshot exceeds the size limit.")
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            raise DataStoreError("Invalid protected application update.") from exc
        self._store.save(
            {**snapshot.state, "documents": documents}, expected_revision=snapshot.revision
        )
        # The loaded input is deliberately single-use; reload for a second edit.
