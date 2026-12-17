"""Explicit first selection of a verified protected profile, not default startup.

A dedicated caller-selected registry has opaque UUID slots and one independently
protected selection record. No absolute source path, plaintext profile data,
automatic selection of an existing slot, replacement, deletion or fallback.
All writers must be closed during review and selection.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from core.legacy_profile_migration import AUDIO_REFERENCE_PREFIX, stage_fresh_profile
from core.protected_profile_backup import snapshot_completed_stage
from core.protected_repository import (
    ProtectedApplicationRepository,
    validate_application_documents,
    validate_recorded_wav,
)
from core.protected_state_store import AudioObjectInfo, ProfileKeyProtector, ProtectedStateStore
from utils import DataStoreError

SELECTION_FILE = "active.ttstate"
SLOTS_DIRECTORY = "profiles"
_STATE_FILE = "profile.ttstate"
_FORMAT = "active-profile-selection-v1"
_REGISTRY_ENTRIES = {SELECTION_FILE, SELECTION_FILE + ".lock", SLOTS_DIRECTORY}


@dataclass(frozen=True)
class ProfileSelectionPlan:
    """Immutable review tied to the exact staged profile and authenticated audio."""

    slot_id: UUID
    profile_id: UUID
    revision: str
    inventory: tuple[AudioObjectInfo, ...]
    unresolved_references: int
    invalid_recordings: int

    @property
    def ready(self) -> bool:
        return self.unresolved_references == 0 and self.invalid_recordings == 0


def _safe_directory(path: Path) -> Path:
    if path.is_symlink() or path.is_junction() or not path.is_dir():
        raise DataStoreError("Protected registry or slot is missing or unsafe; review recovery.")
    try:
        return path.resolve(strict=True)
    except OSError:
        raise DataStoreError("Protected directory is unavailable; review recovery.") from None


def _parse_id(value: object) -> UUID:
    try:
        if not isinstance(value, str):
            raise ValueError
        identity = UUID(hex=value)
        if identity.hex != value:
            raise ValueError
        return identity
    except ValueError:
        raise DataStoreError("Invalid protected profile selection; review recovery.") from None


class ProtectedProfileSelection:
    """Explicit selection record in a dedicated pre-existing protected root.

    The caller creates a dedicated root and its profiles directory and stages
    at profiles/<uuid.hex>/profile.ttstate using the existing closed-stage APIs.
    Never use a legacy/output directory as the registry. This API is not yet
    connected to the default AppService or data path configuration.
    """

    def __init__(self, root: Path, protector: ProfileKeyProtector) -> None:
        self.root = root.expanduser().absolute()
        self._protector = protector

    def _root(self) -> Path:
        root = _safe_directory(self.root)
        try:
            if {entry.name for entry in root.iterdir()} - _REGISTRY_ENTRIES:
                raise DataStoreError("Protected registry contains unexpected entries; review.")
        except OSError:
            raise DataStoreError("Protected registry could not be inspected.") from None
        _safe_directory(root / SLOTS_DIRECTORY)
        return root

    def _selector(self) -> ProtectedStateStore:
        return ProtectedStateStore(self._root() / SELECTION_FILE, self._protector)

    def _stage(self, slot_id: UUID) -> ProtectedStateStore:
        if not isinstance(slot_id, UUID):
            raise DataStoreError("Select an explicit opaque protected slot.")
        root = self._root()
        slots = _safe_directory(root / SLOTS_DIRECTORY)
        slot = _safe_directory(slots / slot_id.hex)
        if slot.parent != slots or slot.name != slot_id.hex:
            raise DataStoreError("Protected slot is outside the dedicated registry.")
        return ProtectedStateStore(slot / _STATE_FILE, self._protector)

    @staticmethod
    def _require_absent(selector: ProtectedStateStore) -> None:
        path = selector.path
        if path.exists() or path.is_symlink() or path.is_junction():
            raise DataStoreError("A selection already exists; preserve it for explicit recovery.")

    @staticmethod
    def _require_present(selector: ProtectedStateStore) -> None:
        path = selector.path
        if path.is_symlink() or path.is_junction() or not path.is_file():
            raise DataStoreError("Protected selection is missing or unsafe; review recovery.")

    def _review_stage(self, slot_id: UUID) -> ProfileSelectionPlan:
        store = self._stage(slot_id)
        snapshot = store.load()
        contents = snapshot_completed_stage(store)
        validate_application_documents(snapshot.state["documents"], snapshot.state["audio"])
        history = json.loads(snapshot.state["documents"]["patient_history.json"])
        unresolved = sum(
            1 for row in history["records"].get("voice", [])
            if row.get("audio_saved_path") is not None
            and not row["audio_saved_path"].startswith(AUDIO_REFERENCE_PREFIX)
        )
        invalid = 0
        for name, data in contents.items():
            if name.startswith("audio/"):
                try:
                    validate_recorded_wav(data)
                except DataStoreError:
                    invalid += 1
        inventory = store.inspect_audio_inventory(expected_revision=snapshot.revision)
        expected = {
            UUID(hex=entry["id"]): (entry["bytes"], entry["sha256"])
            for entry in snapshot.state["audio"].values()
        }
        if (
            {row.object_id: (row.byte_count, row.sha256) for row in inventory} != expected
            or store.load() != snapshot
        ):
            raise DataStoreError("Protected stage changed; close writers and inspect again.")
        return ProfileSelectionPlan(
            slot_id, snapshot.profile_id, snapshot.revision, inventory, unresolved, invalid
        )

    def stage_fresh_initial(
        self, slot_id: UUID, *, confirmed: bool,
    ) -> ProfileSelectionPlan:
        """Stage a new blank profile, never selecting or overwriting anything.

        Require a dedicated pristine registry. An existing slot or selector
        lock is evidence of prior activity, not permission to start over.
        The returned plan still needs a separate explicit selection.
        """
        if confirmed is not True:
            raise DataStoreError("Confirm creation of a new protected profile.")
        if not isinstance(slot_id, UUID):
            raise DataStoreError("Select an explicit opaque protected slot.")
        root = self._root()
        slots = _safe_directory(root / SLOTS_DIRECTORY)
        selector = self._selector()
        self._require_absent(selector)
        try:
            if {entry.name for entry in root.iterdir()} != {SLOTS_DIRECTORY} or any(
                slots.iterdir()
            ):
                raise DataStoreError("Registry is not pristine; review existing profiles.")
        except OSError:
            raise DataStoreError("Protected registry could not be inspected.") from None
        staged = stage_fresh_profile(slots / slot_id.hex, self._protector)
        plan = self.review_initial(slot_id)
        if (
            plan.profile_id != staged.profile_id
            or plan.revision != staged.revision
            or not plan.ready
        ):
            raise DataStoreError("Fresh protected stage differs; preserve it for review.")
        try:
            if {entry.name for entry in slots.iterdir()} != {slot_id.hex}:
                raise DataStoreError("Competing protected stages exist; review before selection.")
        except OSError:
            raise DataStoreError("Protected slots could not be inspected.") from None
        return plan

    def review_initial(self, slot_id: UUID) -> ProfileSelectionPlan:
        """Review one explicit completed slot; no selection record is written."""
        self._require_absent(self._selector())
        plan = self._review_stage(slot_id)
        self._require_absent(self._selector())
        return plan

    def select_initial(self, plan: ProfileSelectionPlan, *, confirmed: bool) -> None:
        """Publish the first protected selection, never overwrite a marker.

        Review the exact same stage/actual inventory again. Incomplete,
        unresolved or invalid legacy audio requires a separate explicit
        resolution flow, never a guess, deletion or plaintext fallback.
        """
        if confirmed is not True:
            raise DataStoreError("Confirm the reviewed protected profile selection.")
        if not isinstance(plan, ProfileSelectionPlan) or not plan.ready:
            raise DataStoreError("Resolve protected profile review issues before selection.")
        if self.review_initial(plan.slot_id) != plan:
            raise DataStoreError("Protected selection plan is stale; inspect again.")
        selector = self._selector()
        self._require_absent(selector)
        state = {
            "format": _FORMAT,
            "slot_id": plan.slot_id.hex,
            "profile_id": plan.profile_id.hex,
        }
        # The existing ciphertext-only no-clobber publication arbitrates
        # concurrent first selectors. The stage and original are never modified.
        stage = self._stage(plan.slot_id)
        with stage._locked_verified_snapshot(
            expected_revision=plan.revision, expected_inventory=plan.inventory
        ) as snapshot:
            if snapshot.profile_id != plan.profile_id:
                raise DataStoreError("Protected stage identity changed; inspect it again.")
            committed = selector.create(state)
            if selector.load() != committed:
                raise DataStoreError("Selection could not be verified; preserve it for recovery.")
        self.open_selected()
        # If publication was ambiguous or the post-check fails, never delete an
        # existing authenticated selection or choose another slot automatically.

    def open_selected(self) -> ProtectedApplicationRepository:
        """Open only the authenticated selected slot, or fail closed.

        The marker binds stable stage identity, not its changing state revision.
        Missing/unreadable/invalid selector, key, slot or incomplete stage is
        a recovery condition, including when there are other valid stages.
        """
        selector = self._selector()
        self._require_present(selector)
        selected = selector.load()
        value = selected.state
        if set(value) != {"format", "slot_id", "profile_id"} or value["format"] != _FORMAT:
            raise DataStoreError("Unknown protected selection format; review recovery.")
        slot_id, profile_id = _parse_id(value["slot_id"]), _parse_id(value["profile_id"])
        plan = self._review_stage(slot_id)
        if plan.profile_id != profile_id or not plan.ready:
            raise DataStoreError("Selected protected profile identity or readiness differs.")
        store = self._stage(slot_id)
        repository = ProtectedApplicationRepository(store)
        final = store.load()
        if (
            final.profile_id != profile_id or final.revision != plan.revision
            or selector.load() != selected
        ):
            raise DataStoreError("Protected selection or stage changed while opening; retry.")
        return repository
