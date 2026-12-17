"""Review and explicitly remap legacy audio references in a closed protected stage.

Never dereference a path stored in history: only the explicitly selected closed
legacy profile is read via its existing bounded managed-file snapshot routine.
No plaintext writes, moves, deletion, guessed matches or default activation.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from core.legacy_profile_migration import (
    AUDIO_REFERENCE_PREFIX,
    _snapshot,
    validate_legacy_snapshot,
)
from core.protected_profile_backup import snapshot_completed_stage, validated_stage_catalog
from core.protected_repository import (
    _check_update,
    validate_application_documents,
    validate_recorded_wav,
)
from core.protected_state_store import AudioObjectInfo, ProtectedStateStore
from utils import DataStoreError

_HISTORY = "patient_history.json"
_KEY = ".voice_metrics.key"


@dataclass(frozen=True)
class LegacyAudioMapping:
    """Reviewed history row and verified stable logical target, not a raw path."""

    row_index: int
    logical_name: str

    @property
    def reference(self) -> str:
        return AUDIO_REFERENCE_PREFIX + self.logical_name


@dataclass(frozen=True)
class LegacyAudioMappingPlan:
    """In-memory plan tied to the exact protected state and authenticated audio."""

    profile_id: UUID
    revision: str
    inventory: tuple[AudioObjectInfo, ...]
    mappings: tuple[LegacyAudioMapping, ...]
    unresolved_count: int


def inspect_legacy_audio_mapping(
    store: ProtectedStateStore, source: Path
) -> LegacyAudioMappingPlan:
    """Review raw references against the original explicitly selected legacy source.

    Caller closes all writers first. Only an absolute recorded path in the
    selected canonical managed audio directory, present in source history,
    with matching authenticated voice key and exact catalogued WAV bytes
    qualifies. Relative, external, missing, changed and invalid WAV references
    remain unresolved. Never follow history paths, even for an existence check.
    """
    snapshot = store.load()
    _, identities = validated_stage_catalog(snapshot)
    documents, catalog = snapshot.state["documents"], snapshot.state["audio"]
    validate_application_documents(documents, catalog)
    inventory = store.inspect_audio_inventory(expected_revision=snapshot.revision)
    by_id = {row.object_id: row for row in inventory}
    if set(by_id) != set(identities.values()):
        raise DataStoreError("Protected audio inventory differs; review before mapping.")
    for name, identity in identities.items():
        row, entry = by_id[identity], catalog[name]
        if row.byte_count != entry["bytes"] or row.sha256 != entry["sha256"]:
            raise DataStoreError("Catalogued audio is missing or damaged; preserve the stage.")
    try:
        selected = source.expanduser().absolute()
        if selected.is_symlink() or selected.is_junction():
            raise DataStoreError("Unsafe selected legacy source.")
        selected = selected.resolve(strict=True)
        stage = store.path.parent.resolve(strict=True)
        if selected.is_relative_to(stage) or stage.is_relative_to(selected):
            raise DataStoreError("Legacy source must be separate from the protected stage.")
        original = _snapshot(selected)
        original_docs = validate_legacy_snapshot(original)
        if original_docs[_KEY] != documents[_KEY]:
            raise DataStoreError("Legacy source voice key does not match the protected stage.")
        validate_application_documents(original_docs, {
            name: None for name in original if name.startswith("audio/")
        })
        source_history = json.loads(original_docs[_HISTORY])
        source_refs = {
            row["audio_saved_path"] for row in source_history["records"].get("voice", [])
            if isinstance(row.get("audio_saved_path"), str)
        }
        history = json.loads(documents[_HISTORY])
        mappings: list[LegacyAudioMapping] = []
        unresolved = 0
        # A file is hashed and checked at most once even if multiple rows reference it.
        verified: dict[str, bool] = {}
        for index, row in enumerate(history["records"].get("voice", [])):
            ref = row.get("audio_saved_path")
            if ref is None or ref.startswith(AUDIO_REFERENCE_PREFIX):
                continue
            unresolved += 1
            if ref not in source_refs:
                continue
            historical = Path(ref)
            # Purely lexical comparison; no filesystem operations on historical.
            if (
                not historical.is_absolute() or ".." in historical.parts
                or historical.parent != selected / "audio"
            ):
                continue
            name = "audio/" + historical.name
            if name not in identities or name not in original:
                continue
            if name not in verified:
                data = original[name]
                entry = catalog[name]
                matches = (
                    len(data) == entry["bytes"]
                    and hashlib.sha256(data).hexdigest() == entry["sha256"]
                )
                if matches:
                    try:
                        validate_recorded_wav(data)
                    except DataStoreError:
                        matches = False
                verified[name] = matches
            if verified[name]:
                mappings.append(LegacyAudioMapping(index, name))
                unresolved -= 1
        if store.inspect_audio_inventory(expected_revision=snapshot.revision) != inventory:
            raise DataStoreError("Protected audio changed; inspect it again.")
        if store.load() != snapshot:
            raise DataStoreError("Protected state changed; inspect it again.")
        return LegacyAudioMappingPlan(
            snapshot.profile_id, snapshot.revision, inventory, tuple(mappings), unresolved
        )
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise DataStoreError(
            "Legacy audio mapping could not be verified; preserve the source."
        ) from None


def apply_legacy_audio_mapping(
    store: ProtectedStateStore, source: Path, plan: LegacyAudioMappingPlan, *, confirmed: bool
) -> tuple[str, ...]:
    """Update only reviewed history references; preserve all source/audio bytes.

    Reinspect from the selected source and compare the entire plan, then commit
    with complete authenticated inventory revalidation under the state CAS lock.
    Unresolved references remain untouched, and are not opened automatically.
    """
    if confirmed is not True:
        raise DataStoreError("Confirm the reviewed legacy audio mapping.")
    if not isinstance(plan, LegacyAudioMappingPlan) or not plan.mappings:
        raise DataStoreError("No verified legacy audio references to map.")
    if inspect_legacy_audio_mapping(store, source) != plan:
        raise DataStoreError("Legacy audio mapping plan is stale; inspect it again.")
    snapshot = store.load()
    if snapshot.profile_id != plan.profile_id or snapshot.revision != plan.revision:
        raise DataStoreError("Protected state changed; inspect it again.")
    documents = dict(snapshot.state["documents"])
    catalog = snapshot.state["audio"]
    history = json.loads(documents[_HISTORY])
    for item in plan.mappings:
        history["records"]["voice"][item.row_index]["audio_saved_path"] = item.reference
    documents[_HISTORY] = json.dumps(history, ensure_ascii=False, allow_nan=False)
    _check_update(documents, catalog)
    state = {**snapshot.state, "documents": documents}
    committed = store.save_with_verified_audio_inventory(
        state, expected_revision=plan.revision, expected_inventory=plan.inventory
    )
    verified = snapshot_completed_stage(store)
    if (
        store.load() != committed
        or any(verified[name] != data.encode("utf-8") for name, data in documents.items())
    ):
        raise DataStoreError("Mapped history could not be verified; preserve the stage.")
    return tuple(item.reference for item in plan.mappings)
