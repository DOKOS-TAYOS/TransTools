"""Closed-session administration of protected Store profiles.

The ordinary selected backup/restore/switch/delete/recovery operations are
delegated to ProtectedProfileSelection. This adapter also stages imports when
no selected profile exists (initial or retired), or a closed legacy profile
into an independent slot. No import automatically selects or deletes a slot.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from uuid import UUID

from core.legacy_profile_migration import (
    _snapshot,
    stage_authenticated_snapshot,
    stage_fresh_profile,
)
from core.protected_audio_recovery import (
    AudioRecoveryPlan,
    inspect_orphan_recordings,
    recover_orphan_recordings,
)
from core.protected_backup import decode_portable_archive, read_portable_envelope
from core.protected_legacy_audio_mapping import (
    LegacyAudioMappingPlan,
    apply_legacy_audio_mapping,
    inspect_legacy_audio_mapping,
)
from core.protected_profile_backup import snapshot_completed_stage
from core.protected_profile_selection import (
    ACTIVITY_LOCK,
    SLOTS_DIRECTORY,
    AfterRetirementPlan,
    CorruptSelectionRecoveryPlan,
    MissingSelectionRecoveryPlan,
    ProfileReselectionPlan,
    ProfileSelectionPlan,
    ProtectedProfileSelection,
    RetiredSelectionEvidence,
    SelectionCondition,
    _retired_marker_identity,
    _safe_directory,
)
from core.protected_state_store import ProtectedSnapshot
from utils import DataStoreError


class ImportKind(StrEnum):
    ARCHIVE = "archive"
    LEGACY = "legacy"


@dataclass(frozen=True)
class AdministrationContext:
    condition: SelectionCondition
    registry: Path = field(repr=False)
    current: tuple[ProtectedSnapshot, ProfileSelectionPlan] | None = field(
        default=None, repr=False,
    )
    retired: RetiredSelectionEvidence | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ImportPlan:
    context: AdministrationContext
    kind: ImportKind
    source: Path = field(repr=False)
    slot_id: UUID
    fingerprint: str = field(repr=False)
    unresolved: int
    invalid: int


@dataclass(frozen=True)
class MappingPlan:
    context: AdministrationContext
    slot_id: UUID
    source: Path = field(repr=False)
    mapping: LegacyAudioMappingPlan = field(repr=False)


@dataclass(frozen=True)
class OrphanContext:
    condition: SelectionCondition
    registry: Path = field(repr=False)
    selector: ProtectedSnapshot | None = field(default=None, repr=False)
    retired: RetiredSelectionEvidence | None = field(default=None, repr=False)


@dataclass(frozen=True)
class OrphanReview:
    context: OrphanContext
    slot_id: UUID
    recovery: AudioRecoveryPlan = field(repr=False)


SelectionPlan = (
    ProfileSelectionPlan | ProfileReselectionPlan | MissingSelectionRecoveryPlan
    | CorruptSelectionRecoveryPlan | AfterRetirementPlan
)


@dataclass(frozen=True)
class SelectionChoice:
    condition: SelectionCondition
    slot_id: UUID
    plan: SelectionPlan = field(repr=False)


class ProtectedAdministration:
    """Explicit desktop adapter; the registry activity lease guards mutations.

    Caller owns the closed-session UI. Every review returns only a plan, no
    decrypted documents or raw history. Confirmation rechecks the exact plan.
    This is within the existing cooperative filesystem threat model.
    """

    def __init__(self, selection: ProtectedProfileSelection) -> None:
        self.selection = selection

    def slots(self) -> tuple[UUID, ...]:
        """Enumerate canonical opaque slots, not names or authenticated readiness."""
        root = self.selection._root()
        result: list[UUID] = []
        for path in (root / SLOTS_DIRECTORY).iterdir():
            _safe_directory(path)
            slot = UUID(hex=path.name)
            if slot.hex != path.name:
                raise DataStoreError("Invalid protected profile slot.")
            # Retired-but-present is evidence, never a selectable target.
            if _retired_marker_identity(root, slot) is None:
                result.append(slot)
        return tuple(sorted(result, key=lambda value: value.hex))

    def selected_slot(self) -> UUID | None:
        if self.selection.inspect_selection() is SelectionCondition.AUTHENTICATED_MARKER:
            _, slot, _ = self.selection._read_selection(self.selection._selector())
            return slot
        return None

    def review_open(self, slot_id: UUID) -> ProtectedSnapshot:
        """Bind the explicit Open action to the exact authenticated selector."""
        selected, current = self.selection._review_current_selection()
        if current.slot_id != slot_id:
            raise DataStoreError("Displayed selection changed; review again.")
        return selected

    def _context(
        self, *, initial_under_lease: bool = False, staged: UUID | None = None,
    ) -> AdministrationContext:
        registry = self.selection
        root = registry._root()
        condition = registry.inspect_selection()
        # A first-stage action creates an activity file before it writes a
        # slot. Only this call's already-reviewed pristine context may use
        # that exception; ordinary ambiguous history never permits imports.
        if initial_under_lease:
            registry._require_initial_absent(registry._selector())
            expected = {SLOTS_DIRECTORY, ACTIVITY_LOCK}
            expected_slots = set() if staged is None else {staged.hex}
            if (
                {entry.name for entry in root.iterdir()} != expected
                or {entry.name for entry in (root / SLOTS_DIRECTORY).iterdir()} != expected_slots
            ):
                raise DataStoreError("Initial import context changed; preserve evidence.")
            return AdministrationContext(SelectionCondition.EMPTY_WITHOUT_HISTORY_EVIDENCE, root)
        if condition is SelectionCondition.EMPTY_WITHOUT_HISTORY_EVIDENCE:
            return AdministrationContext(condition, root)
        if condition is SelectionCondition.AUTHENTICATED_MARKER:
            return AdministrationContext(
                condition, root, current=registry._review_current_selection(),
            )
        if condition is SelectionCondition.RETIRED_SELECTION_ABSENT:
            return AdministrationContext(
                condition, root, retired=registry.review_retired_selection(),
            )
        raise DataStoreError("Profile administration requires explicit selection recovery.")

    def review_blank(self) -> AdministrationContext:
        return self._context()

    def stage_blank(
        self, context: AdministrationContext, slot_id: UUID, *, confirmed: bool,
    ) -> ProfileSelectionPlan:
        """Create an independent blank slot; selection is always a separate action."""
        if confirmed is not True or self._context() != context:
            raise DataStoreError("Blank profile review changed or was not confirmed.")
        registry = self.selection
        if context.condition is SelectionCondition.EMPTY_WITHOUT_HISTORY_EVIDENCE:
            return registry.stage_fresh_initial(slot_id, confirmed=True)
        if context.retired is not None:
            return registry.stage_fresh_after_retirement(context.retired, slot_id, confirmed=True)
        with registry._activity():
            if self._context() != context:
                raise DataStoreError("Blank profile review changed; inspect again.")
            staged = stage_fresh_profile(registry._restore_target(slot_id), registry._protector)
            reviewed = registry._review_stage(slot_id)
            if (
                not reviewed.ready or reviewed.profile_id != staged.profile_id
                or reviewed.revision != staged.revision or self._context() != context
            ):
                raise DataStoreError("Blank profile could not be verified; preserve the stage.")
            return reviewed

    def review_selection(self, slot_id: UUID) -> SelectionChoice:
        """Choose the existing explicit review API for the observed selector condition."""
        registry = self.selection
        condition = registry.inspect_selection()
        plan: SelectionPlan
        if condition is SelectionCondition.HISTORY_AMBIGUOUS:
            plan = registry.review_initial(slot_id)
        elif condition is SelectionCondition.MISSING_WITH_LOCK:
            plan = registry.review_missing_recovery(slot_id)
        elif condition is SelectionCondition.STRUCTURAL_DAMAGE:
            plan = registry.review_corrupt_recovery(slot_id)
        elif condition is SelectionCondition.AUTHENTICATED_MARKER:
            plan = registry.review_reselection(slot_id)
        elif condition is SelectionCondition.RETIRED_SELECTION_ABSENT:
            plan = registry.review_after_retirement(slot_id)
        else:
            raise DataStoreError("Selection state requires separate review.")
        if not plan.ready:
            raise DataStoreError("The chosen profile is not ready.")
        return SelectionChoice(condition, slot_id, plan)

    def select(self, choice: SelectionChoice, *, confirmed: bool) -> None:
        if confirmed is not True or self.review_selection(choice.slot_id) != choice:
            raise DataStoreError("Selection review changed or was not confirmed.")
        registry = self.selection
        plan = choice.plan
        if isinstance(plan, ProfileSelectionPlan):
            registry.select_initial(plan, confirmed=True)
        elif isinstance(plan, ProfileReselectionPlan):
            registry.reselect(plan, confirmed=True)
        elif isinstance(plan, MissingSelectionRecoveryPlan):
            registry.recover_missing_selection(plan, confirmed=True)
        elif isinstance(plan, CorruptSelectionRecoveryPlan):
            registry.recover_corrupt_selection(plan, confirmed=True)
        elif isinstance(plan, AfterRetirementPlan):
            registry.select_after_retirement(plan, confirmed=True)
        else:
            raise DataStoreError("Unsupported selection review.")

    def _legacy_source(self, source: Path) -> Path:
        if not source.is_absolute() or ".." in source.parts:
            raise DataStoreError("Choose an absolute closed legacy profile directory.")
        for path in (*reversed(source.parents), source):
            _safe_directory(path)
        source = source.resolve(strict=True)
        root = self.selection._root()
        if source.is_relative_to(root) or root.is_relative_to(source):
            raise DataStoreError("Legacy source must be outside the protected registry.")
        return source

    @staticmethod
    def _legacy_fingerprint(contents: dict[str, bytes]) -> str:
        # File names, lengths and digests unambiguously bind the logical input.
        digest = hashlib.sha256()
        for name, data in sorted(contents.items()):
            encoded = name.encode("utf-8")
            digest.update(len(encoded).to_bytes(4, "big"))
            digest.update(encoded)
            digest.update(len(data).to_bytes(8, "big"))
            digest.update(hashlib.sha256(data).digest())
        return digest.hexdigest()

    def _read_import(
        self, kind: ImportKind, source: Path, password: str,
    ) -> tuple[Path, str, dict[str, bytes]]:
        if kind is ImportKind.ARCHIVE:
            self.selection._require_restore_password(password)
            canonical = self.selection._restore_source(source)
            envelope = read_portable_envelope(canonical)
            return canonical, hashlib.sha256(envelope).hexdigest(), decode_portable_archive(
                envelope, password,
            )
        if kind is ImportKind.LEGACY:
            canonical = self._legacy_source(source)
            contents = _snapshot(canonical)
            return canonical, self._legacy_fingerprint(contents), contents
        raise DataStoreError("Unsupported profile import.")

    def _verify_source(
        self, kind: ImportKind, source: Path, fingerprint: str,
    ) -> None:
        if kind is ImportKind.ARCHIVE:
            canonical = self.selection._restore_source(source)
            actual = hashlib.sha256(read_portable_envelope(canonical)).hexdigest()
        elif kind is ImportKind.LEGACY:
            canonical = self._legacy_source(source)
            actual = self._legacy_fingerprint(_snapshot(canonical))
        else:
            raise DataStoreError("Unsupported profile import.")
        if canonical != source or actual != fingerprint:
            raise DataStoreError("Import source changed; review again.")

    def review_import(
        self, kind: ImportKind, source: Path, slot_id: UUID, password: str = "",
    ) -> ImportPlan:
        """Review authenticated archive or closed managed legacy source before writing."""
        context = self._context()
        self.selection._restore_target(slot_id)
        canonical, fingerprint, contents = self._read_import(kind, source, password)
        unresolved, invalid = self.selection._restore_readiness(contents)
        if invalid or (kind is ImportKind.ARCHIVE and unresolved):
            raise DataStoreError("Import is not ready; preserve the source.")
        if self._context() != context:
            raise DataStoreError("Registry changed during import review.")
        self.selection._restore_target(slot_id)
        self._verify_source(kind, canonical, fingerprint)
        return ImportPlan(context, kind, canonical, slot_id, fingerprint, unresolved, invalid)

    def stage_import(
        self, plan: ImportPlan, password: str = "", *, confirmed: bool,
    ) -> ProfileSelectionPlan:
        """Stage a reviewed independent slot, keeping selector and source untouched."""
        if (
            confirmed is not True or type(plan) is not ImportPlan or plan.invalid != 0
            or (plan.kind is ImportKind.ARCHIVE and plan.unresolved != 0)
        ):
            raise DataStoreError("Confirm a ready reviewed import.")
        if self._context() != plan.context:
            raise DataStoreError("Import plan is stale; review again.")
        self.selection._restore_target(plan.slot_id)
        initial = plan.context.condition is SelectionCondition.EMPTY_WITHOUT_HISTORY_EVIDENCE
        registry = self.selection
        # Reject a wrong password or stale source before an initial activity
        # file can be created. Revalidate exact source bytes under the lease.
        source, fingerprint, contents = self._read_import(plan.kind, plan.source, password)
        if (
            source != plan.source or fingerprint != plan.fingerprint
            or registry._restore_readiness(contents) != (plan.unresolved, plan.invalid)
        ):
            raise DataStoreError("Import source changed; review again.")
        with registry._activity():
            if self._context(initial_under_lease=initial) != plan.context:
                raise DataStoreError("Import registry changed; review again.")
            target = registry._restore_target(plan.slot_id)
            self._verify_source(plan.kind, source, fingerprint)
            stage = stage_authenticated_snapshot(contents, target, registry._protector)
            reviewed = registry._review_stage(plan.slot_id)
            if (
                reviewed.profile_id != stage.profile_id or reviewed.revision != stage.revision
                or reviewed.unresolved_references != plan.unresolved
                or reviewed.invalid_recordings != plan.invalid
                or snapshot_completed_stage(registry._stage(plan.slot_id)) != contents
                or self._context(initial_under_lease=initial, staged=plan.slot_id) != plan.context
            ):
                raise DataStoreError("Import could not be verified; preserve the stage.")
            self._verify_source(plan.kind, source, fingerprint)
            return reviewed

    def _mapping_context(self, slot_id: UUID) -> AdministrationContext:
        # A staged initial import leaves activity history, but its explicit
        # slot can be reviewed with the same initial-selection absence rules.
        registry = self.selection
        root = registry._root()
        condition = registry.inspect_selection()
        if condition is SelectionCondition.HISTORY_AMBIGUOUS:
            registry._require_initial_absent(registry._selector())
            if (
                {entry.name for entry in root.iterdir()} - {SLOTS_DIRECTORY, ACTIVITY_LOCK}
                or slot_id not in self.slots()
            ):
                raise DataStoreError("Initial mapping context is uncertain.")
            return AdministrationContext(condition, root)
        context = self._context()
        if context.current is not None and context.current[1].slot_id == slot_id:
            raise DataStoreError("Cannot map audio in the selected slot.")
        return context

    def review_mapping(self, slot_id: UUID, source: Path) -> MappingPlan:
        context = self._mapping_context(slot_id)
        source = self._legacy_source(source)
        mapping = inspect_legacy_audio_mapping(self.selection._stage(slot_id), source)
        if self._mapping_context(slot_id) != context:
            raise DataStoreError("Registry changed during mapping review.")
        return MappingPlan(context, slot_id, source, mapping)

    def map_legacy_audio(self, plan: MappingPlan, *, confirmed: bool) -> ProfileSelectionPlan:
        if confirmed is not True:
            raise DataStoreError("Confirm the reviewed legacy audio mapping.")
        if not plan.mapping.mappings:
            raise DataStoreError("No verified matching audio references.")
        with self.selection._activity():
            if self.review_mapping(plan.slot_id, plan.source) != plan:
                raise DataStoreError("Mapping plan changed; review again.")
            apply_legacy_audio_mapping(
                self.selection._stage(plan.slot_id), plan.source, plan.mapping, confirmed=True,
            )
            result = self.selection._review_stage(plan.slot_id)
            if self._mapping_context(plan.slot_id) != plan.context:
                raise DataStoreError("Registry changed; preserve the stage.")
            return result

    def _orphan_context(self, slot_id: UUID) -> OrphanContext:
        registry = self.selection
        root = registry._root()
        condition = registry.inspect_selection()
        if condition is SelectionCondition.AUTHENTICATED_MARKER:
            selector, _, _ = registry._read_selection(registry._selector())
            return OrphanContext(condition, root, selector=selector)
        if condition is SelectionCondition.RETIRED_SELECTION_ABSENT:
            return OrphanContext(condition, root, retired=registry.review_retired_selection())
        if condition is SelectionCondition.HISTORY_AMBIGUOUS:
            initial = self._mapping_context(slot_id)
            return OrphanContext(condition, initial.registry)
        raise DataStoreError("Selection state requires separate review before audio recovery.")

    def review_orphans(self, slot_id: UUID) -> OrphanReview:
        """Review valid unreferenced audio without requiring a ready stage."""
        context = self._orphan_context(slot_id)
        stage = self.selection._stage(slot_id)
        if (
            stage.lock_path.is_symlink() or stage.lock_path.is_junction()
            or not stage.lock_path.is_file()
        ):
            raise DataStoreError("Historical stage lock is missing or unsafe.")
        recovery = inspect_orphan_recordings(stage)
        if context.selector is not None:
            current, profile = self.selection._selection_ids(context.selector.state)
            if current == slot_id and profile != recovery.profile_id:
                raise DataStoreError("Selected profile identity differs; preserve evidence.")
        if self._orphan_context(slot_id) != context:
            raise DataStoreError("Selection changed during audio recovery review.")
        return OrphanReview(context, slot_id, recovery)

    def recover_orphans(self, plan: OrphanReview, *, confirmed: bool) -> int:
        """Adopt only verified audio, preserving all history and the selector."""
        if confirmed is not True or not plan.recovery.recovered:
            raise DataStoreError("Confirm the reviewed standalone audio recovery.")
        with self.selection._activity():
            if self.review_orphans(plan.slot_id) != plan:
                raise DataStoreError("Audio recovery plan changed; inspect again.")
            recovered = recover_orphan_recordings(
                self.selection._stage(plan.slot_id), plan.recovery, confirmed=True,
            )
            if self._orphan_context(plan.slot_id) != plan.context:
                raise DataStoreError("Selection changed; preserve the recovered stage.")
            return len(recovered)
