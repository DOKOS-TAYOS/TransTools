"""Explicit non-destructive recovery of authenticated unreferenced WAV objects.

Use only with all writers closed, before activation. Recover as standalone audio;
a failed transaction's uncommitted record/metrics and timestamp cannot be inferred.
No plaintext file, automatic deletion, quarantine, or fallback.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from uuid import UUID

from core.active_profile_crypto import MAX_PLAINTEXT_BYTES
from core.legacy_profile_migration import AUDIO_REFERENCE_PREFIX, MAX_MANAGED_FILES
from core.protected_profile_backup import snapshot_completed_stage, validated_stage_catalog
from core.protected_repository import validate_application_documents, validate_recorded_wav
from core.protected_state_store import AudioObjectInfo, ProtectedStateStore
from utils import DataStoreError


@dataclass(frozen=True)
class RecoveredAudio:
    """One explicitly reviewed object and its proposed stable logical name."""

    object: AudioObjectInfo
    logical_name: str

    @property
    def reference(self) -> str:
        return AUDIO_REFERENCE_PREFIX + self.logical_name


@dataclass(frozen=True)
class AudioRecoveryPlan:
    """Review is bound to the exact profile, revision, full inventory and object IDs."""

    profile_id: UUID
    revision: str
    inventory: tuple[AudioObjectInfo, ...]
    recovered: tuple[RecoveredAudio, ...]


def inspect_orphan_recordings(store: ProtectedStateStore) -> AudioRecoveryPlan:
    """Inspect an otherwise complete stage without mutating its state or audio.

    Reject missing/corrupt catalogued audio, unsafe filenames, invalid orphan WAV,
    unsupported document versions, and exceeded logical limits. No guessing
    whether an orphan belongs to a voice entry. All objects stay encrypted on disk.
    """
    snapshot = store.load()
    documents, catalog_ids = validated_stage_catalog(snapshot)
    catalog = snapshot.state["audio"]
    validate_application_documents(snapshot.state["documents"], catalog)
    inventory = store.inspect_audio_inventory(expected_revision=snapshot.revision)
    by_id = {row.object_id: row for row in inventory}
    for name, object_id in catalog_ids.items():
        row = by_id.get(object_id)
        entry = catalog[name]
        if (
            row is None or row.byte_count != entry["bytes"] or row.sha256 != entry["sha256"]
        ):
            raise DataStoreError("Catalogued audio is missing or damaged; preserve the stage.")
    if (
        len(documents) + len(inventory) > MAX_MANAGED_FILES
        or sum(len(data) for data in documents.values())
        + sum(row.byte_count for row in inventory) > MAX_PLAINTEXT_BYTES
    ):
        raise DataStoreError("Recovering recordings would exceed protected snapshot limits.")
    catalogued = set(catalog_ids.values())
    names = {name.casefold() for name in catalog}
    recovered: list[RecoveredAudio] = []
    for row in inventory:
        if row.object_id in catalogued:
            continue
        wav = store.read_audio(row.object_id, expected_revision=snapshot.revision)
        if len(wav) != row.byte_count or hashlib.sha256(wav).hexdigest() != row.sha256:
            raise DataStoreError("Unreferenced audio changed; inspect it again.")
        validate_recorded_wav(wav)
        name = f"audio/recovered_{row.object_id.hex}.wav"
        if name.casefold() in names:
            raise DataStoreError("Recovery name conflicts; preserve all recordings.")
        names.add(name.casefold())
        recovered.append(RecoveredAudio(row, name))
    if store.inspect_audio_inventory(expected_revision=snapshot.revision) != inventory:
        raise DataStoreError("Protected audio inventory changed; inspect it again.")
    if store.load() != snapshot:
        raise DataStoreError("Protected state changed; inspect it again.")
    return AudioRecoveryPlan(snapshot.profile_id, snapshot.revision, inventory, tuple(recovered))


def recover_orphan_recordings(
    store: ProtectedStateStore, plan: AudioRecoveryPlan, *, confirmed: bool
) -> tuple[str, ...]:
    """Adopt every reviewed valid orphan as audio-only after explicit consent.

    Reinspect before commit and verify the exact full inventory again under the
    same cooperative lock as the state CAS. Never copy or delete any object.
    Reopen after an uncertain failure; reinspection cannot duplicate an already
    adopted object. Documents/history remain byte-exact.
    """
    if not confirmed:
        raise DataStoreError("Confirm the reviewed standalone audio recovery.")
    if not isinstance(plan, AudioRecoveryPlan) or not plan.recovered:
        raise DataStoreError("No reviewed unreferenced recording to recover.")
    if inspect_orphan_recordings(store) != plan:
        raise DataStoreError("Recovery plan is stale; inspect it again.")
    snapshot = store.load()
    if snapshot.profile_id != plan.profile_id or snapshot.revision != plan.revision:
        raise DataStoreError("Protected profile changed; inspect it again.")
    catalog = dict(snapshot.state["audio"])
    for item in plan.recovered:
        catalog[item.logical_name] = {
            "id": item.object.object_id.hex,
            "bytes": item.object.byte_count,
            "sha256": item.object.sha256,
        }
    state = {**snapshot.state, "audio": catalog}
    store.save_with_verified_audio_inventory(
        state, expected_revision=plan.revision, expected_inventory=plan.inventory
    )
    verified = snapshot_completed_stage(store)
    if any(item.logical_name not in verified for item in plan.recovered):
        raise DataStoreError("Recovered catalog could not be verified; preserve the stage.")
    return tuple(item.reference for item in plan.recovered)
