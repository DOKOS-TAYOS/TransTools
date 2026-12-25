"""Explicit selection and reselection of verified profiles, not default startup.

A dedicated caller-selected registry has opaque UUID slots and one independently
protected selection record. No absolute source path or plaintext in the selector,
automatic selection of an existing slot, replacement of profile data or fallback.
Deletion requires a separately reviewed complete slot; deleting the selected
slot leaves explicit retirement history and no automatically selected profile.
All writers must be closed during review. Explicit administrative operations and
active sessions share an outer activity lock; isolated stage APIs remain
closed-writer operations.
"""
from __future__ import annotations

import hashlib
import json
import ntpath
import os
import re
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PurePath, PureWindowsPath
from uuid import UUID

from core import protected_state_store
from core.active_profile_crypto import open_profile_data
from core.legacy_profile_migration import (
    AUDIO_REFERENCE_PREFIX,
    stage_authenticated_snapshot,
    stage_fresh_profile,
    validate_legacy_snapshot,
)
from core.protected_backup import decode_portable_archive, read_portable_envelope
from core.protected_deletion import (
    DeletionEntry,
    finish_reviewed_deletion,
    remove_reviewed_payload,
    review_deletion_entries,
)
from core.protected_profile_backup import (
    _prepare_backup_envelope,
    _publish_backup_envelope,
    snapshot_completed_stage,
)
from core.protected_repository import (
    ProtectedApplicationRepository,
    validate_application_documents,
    validate_recorded_wav,
)
from core.protected_state_store import (
    AudioObjectInfo,
    ProfileKeyProtector,
    ProtectedSnapshot,
    ProtectedStateStore,
)
from utils import DataStoreError

SELECTION_FILE = "active.ttstate"
SLOTS_DIRECTORY = "profiles"
_STATE_FILE = "profile.ttstate"
_FORMAT = "active-profile-selection-v1"
RECOVERY_DIRECTORY = "selector-recovery"
RETIRED_DIRECTORY = "retired-slots"
ACTIVITY_LOCK = "registry-activity.lock"
_REGISTRY_ENTRIES = {
    SELECTION_FILE, SELECTION_FILE + ".lock", SLOTS_DIRECTORY, RECOVERY_DIRECTORY,
    ACTIVITY_LOCK, RETIRED_DIRECTORY,
}
_EVIDENCE_NAME = re.compile(r"[0-9a-f]{64}\.ttstate")
_RETIRED_NAME = re.compile(r"[0-9a-f]{32}\.retired")


class SelectionCondition(StrEnum):
    """Marker-only observation, never permission to select or modify a profile."""

    EMPTY_WITHOUT_HISTORY_EVIDENCE = "empty-without-history-evidence"
    HISTORY_AMBIGUOUS = "history-ambiguous"
    MISSING_WITH_LOCK = "missing-with-lock"
    STRUCTURAL_DAMAGE = "recognized-structural-damage"
    UNRECOGNIZED_FORMAT = "unrecognized-format"
    AUTHENTICATION_OR_KEY_FAILURE = "authentication-or-key-failure"
    AUTHENTICATED_INVALID_MARKER = "authenticated-invalid-marker"
    AUTHENTICATED_MARKER = "authenticated-marker"
    RETIRED_SELECTION_ABSENT = "retired-selection-slot-absent"
    RETIRED_SELECTION_REMAINS = "retired-selection-slot-remains"
    UNAVAILABLE = "unavailable-or-unsafe"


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


@dataclass(frozen=True)
class ProfileReselectionPlan:
    """Review of the exact old selector and both complete profile stages."""

    selector_id: UUID
    selector_revision: str
    current: ProfileSelectionPlan
    target: ProfileSelectionPlan

    @property
    def ready(self) -> bool:
        return (
            self.current.ready
            and self.target.ready
            and self.current.slot_id != self.target.slot_id
            and self.current.profile_id != self.target.profile_id
        )


@dataclass(frozen=True)
class SelectedBackupPlan:
    """Review of a healthy selected stage and one absent external destination."""

    selector_id: UUID
    selector_revision: str
    stage: ProfileSelectionPlan
    destination: Path = field(repr=False)


@dataclass(frozen=True)
class SelectedRestorePlan:
    """Review of exact ciphertext and one absent inactive slot in a healthy registry."""

    selector_id: UUID
    selector_revision: str
    current: ProfileSelectionPlan
    target_slot_id: UUID
    registry_root: Path = field(repr=False)
    source: Path = field(repr=False)
    archive_sha256: str
    archive_size: int
    unresolved_references: int
    invalid_recordings: int

    @property
    def ready(self) -> bool:
        return (
            self.current.ready and self.unresolved_references == 0
            and self.invalid_recordings == 0
        )


@dataclass(frozen=True)
class InactiveDeletionPlan:
    """Review of one complete inactive stage, precise entries and current selection."""

    registry_root: Path = field(repr=False)
    selector_id: UUID
    selector_revision: str
    current: ProfileSelectionPlan
    target: ProfileSelectionPlan
    entries: tuple[DeletionEntry, ...] = field(repr=False)

    @property
    def ready(self) -> bool:
        return (
            self.current.ready and self.target.ready
            and self.current.slot_id != self.target.slot_id
            and self.current.profile_id != self.target.profile_id
        )


@dataclass(frozen=True)
class SelectedDeletionPlan:
    """Exact review of the selected complete slot, not a profile switch."""

    registry_root: Path = field(repr=False)
    selector_id: UUID
    selector_revision: str
    target: ProfileSelectionPlan
    entries: tuple[DeletionEntry, ...] = field(repr=False)

    @property
    def ready(self) -> bool:
        return self.target.ready


@dataclass(frozen=True)
class RetiredSelectionEvidence:
    """Authenticated former selection plus observed marker and absent slot.

    This is not authenticated evidence of successful destruction.
    """

    registry_root: Path = field(repr=False)
    selector_id: UUID
    selector_revision: str
    slot_id: UUID
    profile_id: UUID
    marker_identity: tuple[int, int, int] = field(repr=False)


@dataclass(frozen=True)
class AfterRetirementPlan:
    """Review of a different complete slot after the former selection was retired."""

    former: RetiredSelectionEvidence
    target: ProfileSelectionPlan

    @property
    def ready(self) -> bool:
        return (
            self.target.ready and self.target.slot_id != self.former.slot_id
            and self.target.profile_id != self.former.profile_id
        )


@dataclass(frozen=True)
class MissingSelectionRecoveryPlan:
    """Explicit target review after loss of a previously attempted selector."""

    target: ProfileSelectionPlan

    @property
    def ready(self) -> bool:
        return self.target.ready


@dataclass(frozen=True)
class CorruptSelectionRecoveryPlan:
    """Explicit target and exact recognized malformed version-1 marker."""

    target: ProfileSelectionPlan
    marker_sha256: str
    marker_size: int

    @property
    def ready(self) -> bool:
        return self.target.ready


def _is_reserved_path(path: PurePath) -> bool:
    """Use current Windows reserved-path rules, with a Python 3.12 fallback."""
    if not isinstance(path, PureWindowsPath):
        return False
    isreserved = getattr(ntpath, "isreserved", None)
    if isreserved is not None:
        return bool(isreserved(path))
    # Python 3.12 has no ntpath.isreserved; the pathlib API is still supported.
    return path.is_reserved()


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


def _require_retired_marker(path: Path) -> None:
    info = path.lstat()
    if (
        not _RETIRED_NAME.fullmatch(path.name) or not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1 or info.st_size != 0
        or getattr(info, "st_file_attributes", 0) & 0x400
    ):
        raise DataStoreError("Unsafe retired-slot evidence; inspect registry.")


def _retired_marker_identity(root: Path, slot_id: UUID) -> tuple[int, int, int] | None:
    marker = root / RETIRED_DIRECTORY / (slot_id.hex + ".retired")
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return None
    _require_retired_marker(marker)
    return info.st_dev, info.st_ino, info.st_mtime_ns


def _slot_absent(root: Path, slot_id: UUID) -> bool:
    # lstat also detects dangling links, junctions and unexpected regular files.
    try:
        (root / SLOTS_DIRECTORY / slot_id.hex).lstat()
    except FileNotFoundError:
        return True
    return False


def _safe_retirement_directory(path: Path) -> Path:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise DataStoreError("Unsafe retired-slot directory; inspect registry.")
    return _safe_directory(path)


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
        protected_state_store._check_path(root / ACTIVITY_LOCK)
        evidence = root / RECOVERY_DIRECTORY
        if evidence.exists() or evidence.is_symlink() or evidence.is_junction():
            directory = _safe_directory(evidence)
            try:
                for entry in directory.iterdir():
                    if (
                        not _EVIDENCE_NAME.fullmatch(entry.name)
                        or entry.is_symlink() or entry.is_junction() or not entry.is_file()
                    ):
                        raise DataStoreError("Unsafe selector evidence; inspect registry.")
            except OSError:
                raise DataStoreError("Cannot inspect selection recovery evidence.") from None
        retired = root / RETIRED_DIRECTORY
        if retired.exists() or retired.is_symlink() or retired.is_junction():
            try:
                directory = _safe_retirement_directory(retired)
                for entry in directory.iterdir():
                    _require_retired_marker(entry)
            except OSError:
                raise DataStoreError("Cannot inspect retired-slot evidence.") from None
        return root

    def _selector(self) -> ProtectedStateStore:
        return ProtectedStateStore(self._root() / SELECTION_FILE, self._protector)

    @contextmanager
    def _activity(self) -> Iterator[None]:
        """Serialize explicit selector writes and active application sessions.

        The non-sensitive coordination file is separate from the historical
        selector lock. Never delete it, and take this outer lock before any
        stage or selector lock. All cooperating writers use the same path.
        """
        path = self._root() / ACTIVITY_LOCK
        with protected_state_store._exclusive_lock(path):
            yield

    def inspect_selection(self) -> SelectionCondition:
        """Inspect marker and history evidence only, without creating any files.

        Neither the empty-directory observation nor authenticated marker implies
        the former slot is known, or that a profile is complete and ready.
        Never use this observation as a recovery authorization. Close all writers.
        """
        try:
            selector = self._selector()
            protected_state_store._check_path(selector.path)
            protected_state_store._check_path(selector.lock_path)
            if not selector.lock_path.exists():
                if (
                    selector.path.exists()
                    or (selector.path.parent / RECOVERY_DIRECTORY).exists()
                    or (selector.path.parent / ACTIVITY_LOCK).exists()
                    or (selector.path.parent / RETIRED_DIRECTORY).exists()
                    or any((selector.path.parent / SLOTS_DIRECTORY).iterdir())
                ):
                    return SelectionCondition.HISTORY_AMBIGUOUS
                return SelectionCondition.EMPTY_WITHOUT_HISTORY_EVIDENCE
            with protected_state_store._exclusive_lock(selector.lock_path, create=False):
                protected_state_store._check_path(selector.path)
                if not selector.path.exists():
                    return SelectionCondition.MISSING_WITH_LOCK
                raw = selector._read()
                if not raw.startswith(protected_state_store._MAGIC):
                    return SelectionCondition.UNRECOGNIZED_FORMAT
                try:
                    identity, wrapped, envelope = protected_state_store._split(raw)
                except DataStoreError:
                    return SelectionCondition.STRUCTURAL_DAMAGE
                try:
                    key = self._protector.unwrap(wrapped)
                    plain = open_profile_data(key, envelope, purpose="state", object_id=identity)
                except DataStoreError:
                    # Do not distinguish a lost/wrong key from ciphertext damage.
                    return SelectionCondition.AUTHENTICATION_OR_KEY_FAILURE
                try:
                    value = protected_state_store._deserialize(plain)
                    slot_id, _ = self._selection_ids(value)
                except DataStoreError:
                    return SelectionCondition.AUTHENTICATED_INVALID_MARKER
                if _retired_marker_identity(selector.path.parent, slot_id) is not None:
                    if _slot_absent(selector.path.parent, slot_id):
                        return SelectionCondition.RETIRED_SELECTION_ABSENT
                    return SelectionCondition.RETIRED_SELECTION_REMAINS
                return SelectionCondition.AUTHENTICATED_MARKER
        except (DataStoreError, OSError):
            return SelectionCondition.UNAVAILABLE

    def _stage(self, slot_id: UUID) -> ProtectedStateStore:
        if not isinstance(slot_id, UUID):
            raise DataStoreError("Select an explicit opaque protected slot.")
        root = self._root()
        if (root / RETIRED_DIRECTORY / (slot_id.hex + ".retired")).exists():
            raise DataStoreError("Protected slot was retired; preserve it for review.")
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

    @classmethod
    def _require_initial_absent(cls, selector: ProtectedStateStore) -> None:
        cls._require_absent(selector)
        lock = selector.lock_path
        evidence = selector.path.parent / RECOVERY_DIRECTORY
        retired = selector.path.parent / RETIRED_DIRECTORY
        if (
            lock.exists() or lock.is_symlink() or lock.is_junction()
            or evidence.exists() or evidence.is_symlink() or evidence.is_junction()
            or retired.exists() or retired.is_symlink() or retired.is_junction()
        ):
            raise DataStoreError("Prior selection activity; review explicit recovery.")

    @classmethod
    def _require_missing_recovery(cls, selector: ProtectedStateStore) -> None:
        cls._require_absent(selector)
        lock = selector.lock_path
        # The persistent non-sensitive lock is only a sign of prior activity,
        # not proof of the former selection or a substitute for an OS lock.
        if lock.is_symlink() or lock.is_junction() or not lock.is_file():
            raise DataStoreError("Missing or unsafe selection lock; review registry history.")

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
        self._require_initial_absent(self._selector())
        plan = self._review_stage(slot_id)
        self._require_initial_absent(self._selector())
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
        with self._activity():
            if self.review_initial(plan.slot_id) != plan:
                raise DataStoreError("Protected selection plan is stale; inspect again.")
            selector = self._selector()
            self._require_initial_absent(selector)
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
                if selector.load(existing_lock_only=True) != committed:
                    raise DataStoreError(
                        "Selection could not be verified; preserve it for recovery."
                    )
            self.open_selected()
            # If publication was ambiguous or the post-check fails, never delete an
            # existing authenticated selection or choose another slot automatically.

    def review_missing_recovery(self, slot_id: UUID) -> MissingSelectionRecoveryPlan:
        """Review one explicit ready target when a selector is absent.

        The non-sensitive persistent lock must still exist. It does not identify
        the former slot. A present, corrupt or unsafe marker is never repaired
        here, and a missing lock requires separate registry-history review.
        """
        self._require_missing_recovery(self._selector())
        target = self._review_stage(slot_id)
        if not target.ready:
            raise DataStoreError("Resolve protected profile review issues before recovery.")
        self._require_missing_recovery(self._selector())
        return MissingSelectionRecoveryPlan(target)

    def recover_missing_selection(
        self, plan: MissingSelectionRecoveryPlan, *, confirmed: bool,
    ) -> None:
        """Create only an absent marker, from a fresh explicitly confirmed review.

        Do not infer the original slot, overwrite a marker, change a profile,
        delete a lock, or automatically retry an uncertain publication.
        """
        if confirmed is not True:
            raise DataStoreError("Confirm the reviewed missing-selection recovery.")
        if (
            not isinstance(plan, MissingSelectionRecoveryPlan)
            or not isinstance(plan.target, ProfileSelectionPlan)
            or not plan.ready
        ):
            raise DataStoreError("Resolve protected profile review issues before recovery.")
        with self._activity():
            target = plan.target
            if self.review_missing_recovery(target.slot_id) != plan:
                raise DataStoreError("Missing-selection recovery plan is stale; inspect again.")
            selector = self._selector()
            stage = self._stage(target.slot_id)
            with stage._locked_verified_snapshot(
                expected_revision=target.revision, expected_inventory=target.inventory
            ) as snapshot:
                if snapshot.profile_id != target.profile_id:
                    raise DataStoreError("Protected stage identity changed; inspect it again.")
                self._require_missing_recovery(selector)
                # Existing ciphertext-only no-clobber creation arbitrates competing
                # recoveries, even if a marker appears after the absence check.
                committed = selector.create({
                    "format": _FORMAT,
                    "slot_id": target.slot_id.hex,
                    "profile_id": target.profile_id.hex,
                })
                if selector.load(existing_lock_only=True) != committed:
                    raise DataStoreError("Recovery could not be verified; preserve it for review.")
            self.open_selected()
            if selector.load(existing_lock_only=True) != committed:
                raise DataStoreError("Recovered selection changed while opening; inspect it again.")

    @classmethod
    def _malformed_marker(cls, selector: ProtectedStateStore) -> bytes:
        """Only recognized version-1 structural damage; no attempt to unwrap a key."""
        cls._require_present(selector)
        lock = selector.lock_path
        if lock.is_symlink() or lock.is_junction() or not lock.is_file():
            raise DataStoreError("Missing or unsafe selection lock; review registry history.")
        raw = selector._read()
        if not raw.startswith(protected_state_store._MAGIC):
            raise DataStoreError("Unrecognized selection format; preserve for separate review.")
        try:
            protected_state_store._split(raw)
        except DataStoreError:
            return raw
        raise DataStoreError("Selection structure is intact; review authentication or key.")

    def review_corrupt_recovery(self, slot_id: UUID) -> CorruptSelectionRecoveryPlan:
        """Review one explicit ready target, not the identity of the former selection."""
        selector = self._selector()
        # Do not create a missing lock during review.
        self._malformed_marker(selector)
        with protected_state_store._exclusive_lock(selector.lock_path, create=False):
            raw = self._malformed_marker(selector)
        target = self._review_stage(slot_id)
        if not target.ready:
            raise DataStoreError("Resolve protected profile review issues before recovery.")
        with protected_state_store._exclusive_lock(selector.lock_path, create=False):
            if self._malformed_marker(selector) != raw:
                raise DataStoreError("Damaged selection changed; inspect it again.")
        return CorruptSelectionRecoveryPlan(
            target, hashlib.sha256(raw).hexdigest(), len(raw),
        )

    def recover_corrupt_selection(
        self, plan: CorruptSelectionRecoveryPlan, *, confirmed: bool,
    ) -> None:
        """Retain the exact old file before publishing a new independently encrypted selector."""
        if confirmed is not True:
            raise DataStoreError("Confirm the reviewed damaged-selection recovery.")
        if (
            not isinstance(plan, CorruptSelectionRecoveryPlan)
            or not isinstance(plan.target, ProfileSelectionPlan)
            or not plan.ready
        ):
            raise DataStoreError("Resolve protected profile review issues before recovery.")
        with self._activity():
            target = plan.target
            if self.review_corrupt_recovery(target.slot_id) != plan:
                raise DataStoreError("Damaged selection recovery plan is stale; inspect again.")
            selector = self._selector()
            stage = self._stage(target.slot_id)
            with stage._locked_verified_snapshot(
                expected_revision=target.revision, expected_inventory=target.inventory
            ) as snapshot:
                if snapshot.profile_id != target.profile_id:
                    raise DataStoreError("Protected stage identity changed; inspect it again.")
                with protected_state_store._exclusive_lock(selector.lock_path, create=False):
                    raw = self._malformed_marker(selector)
                    if len(raw) != plan.marker_size or hashlib.sha256(raw).hexdigest() != (
                        plan.marker_sha256
                    ):
                        raise DataStoreError("Damaged selection changed; inspect it again.")
                    committed, data = selector._prepare_create({
                        "format": _FORMAT,
                        "slot_id": target.slot_id.hex,
                        "profile_id": target.profile_id.hex,
                    })
                    directory = self._root() / RECOVERY_DIRECTORY
                    try:
                        directory.mkdir(mode=0o700, exist_ok=True)
                        directory = _safe_directory(directory)
                        evidence = directory / (plan.marker_sha256 + ".ttstate")
                        # An existing evidence file must match exactly. Never clobber it.
                        if not evidence.exists() and not evidence.is_symlink():
                            os.link(selector.path, evidence)
                        if (
                            evidence.is_symlink() or evidence.is_junction()
                            or not evidence.is_file()
                        ):
                            raise DataStoreError("Unsafe damaged-selection evidence.")
                        with evidence.open("rb") as stream:
                            if stream.read(len(raw) + 1) != raw:
                                raise DataStoreError("Damaged-selection evidence differs.")
                    except OSError:
                        raise DataStoreError("Cannot preserve damaged selection.") from None
                    if selector._read() != raw:
                        raise DataStoreError("Damaged selection changed; inspect again.")
                    # The exact prior bytes are retained independently of the pathname
                    # replacement. Neither evidence nor a possibly committed marker is
                    # deleted after uncertain publication.
                    protected_state_store._write_ciphertext(selector.path, data, create=False)
                    if selector._open(selector._read())[0] != committed:
                        raise DataStoreError("Recovery could not be verified; preserve for review.")
            self.open_selected()
            if selector.load(existing_lock_only=True) != committed:
                raise DataStoreError("Recovered selection changed while opening; inspect it again.")

    @staticmethod
    def _selection_ids(value: dict[str, object]) -> tuple[UUID, UUID]:
        if set(value) != {"format", "slot_id", "profile_id"} or value["format"] != _FORMAT:
            raise DataStoreError("Unknown protected selection format; review recovery.")
        return _parse_id(value["slot_id"]), _parse_id(value["profile_id"])

    def _read_selection(
        self, selector: ProtectedStateStore,
    ) -> tuple[ProtectedSnapshot, UUID, UUID]:
        self._require_present(selector)
        selected = selector.load(existing_lock_only=True)
        slot_id, profile_id = self._selection_ids(selected.state)
        return selected, slot_id, profile_id

    def review_reselection(self, slot_id: UUID) -> ProfileReselectionPlan:
        """Review a deliberate switch from a healthy selection to another slot.

        No implicit rollback, slot discovery or recovery from a damaged selector.
        All writers must be closed; both stages and the selector are rechecked
        before the separate confirmed commit.
        """
        selector = self._selector()
        selected, current_slot, current_profile = self._read_selection(selector)
        if not isinstance(slot_id, UUID) or slot_id == current_slot:
            raise DataStoreError("Choose a different explicit protected slot.")
        current = self._review_stage(current_slot)
        target = self._review_stage(slot_id)
        plan = ProfileReselectionPlan(
            selected.profile_id, selected.revision, current, target,
        )
        if current.profile_id != current_profile or not plan.ready:
            raise DataStoreError("Resolve protected profile review issues before switching.")
        if selector.load(existing_lock_only=True) != selected:
            raise DataStoreError("Protected selection changed; inspect it again.")
        return plan

    def reselect(self, plan: ProfileReselectionPlan, *, confirmed: bool) -> None:
        """CAS-switch only the selector; preserve both profile trees.

        A return to a previous slot requires a new review and confirmation.
        Missing, corrupt or unready current selections are recovery conditions.
        Uncertain publication is never followed by an automatic retry or rollback.
        """
        if confirmed is not True:
            raise DataStoreError("Confirm the reviewed protected profile switch.")
        if (
            not isinstance(plan, ProfileReselectionPlan)
            or not isinstance(plan.current, ProfileSelectionPlan)
            or not isinstance(plan.target, ProfileSelectionPlan)
            or not plan.ready
        ):
            raise DataStoreError("Resolve protected profile review issues before switching.")
        with self._activity():
            if self.review_reselection(plan.target.slot_id) != plan:
                raise DataStoreError("Protected switch plan is stale; inspect again.")
            selector = self._selector()
            # A consistent opaque-slot lock order prevents A->B/B->A deadlock.
            # All stage locks precede the distinct selector lock used by save().
            with ExitStack() as stack:
                reviews = sorted((plan.current, plan.target), key=lambda row: row.slot_id.hex)
                for reviewed in reviews:
                    stage = self._stage(reviewed.slot_id)
                    snapshot = stack.enter_context(
                        stage._locked_verified_snapshot(
                            expected_revision=reviewed.revision,
                            expected_inventory=reviewed.inventory,
                        )
                    )
                    if snapshot.profile_id != reviewed.profile_id:
                        raise DataStoreError("Protected stage identity changed; inspect again.")
                selected, current_slot, current_profile = self._read_selection(selector)
                if (
                    selected.profile_id != plan.selector_id
                    or selected.revision != plan.selector_revision
                    or current_slot != plan.current.slot_id
                    or current_profile != plan.current.profile_id
                ):
                    raise DataStoreError("Protected selection changed; inspect it again.")
                committed = selector.save(
                    {
                        "format": _FORMAT,
                        "slot_id": plan.target.slot_id.hex,
                        "profile_id": plan.target.profile_id.hex,
                    },
                    expected_revision=plan.selector_revision,
                )
                if selector.load(existing_lock_only=True) != committed:
                    raise DataStoreError("Switch could not be verified; preserve it for review.")
            self.open_selected()
            if selector.load(existing_lock_only=True) != committed:
                raise DataStoreError("Protected selection changed while opening; inspect it again.")

    def _external_backup_path(self, destination: Path) -> Path:
        """Require an explicit archive path outside the whole dedicated registry."""
        if (
            not isinstance(destination, Path) or not destination.is_absolute()
            or ".." in destination.parts or destination.suffix.lower() != ".ttbackup"
            or ":" in destination.name or _is_reserved_path(destination)
            or destination.name.endswith((" ", "."))
        ):
            raise DataStoreError("Choose an absolute external .ttbackup file.")
        for parent in destination.parents:
            _safe_directory(parent)
        canonical = destination.parent.resolve(strict=True) / destination.name
        if canonical.is_relative_to(self._root()):
            raise DataStoreError("Backup destination must be outside the protected registry.")
        protected_state_store._check_path(canonical)
        return canonical

    def _backup_destination(self, destination: Path) -> Path:
        canonical = self._external_backup_path(destination)
        if canonical.exists():
            raise DataStoreError("Backup destination already exists.")
        return canonical

    def _review_current_selection(self) -> tuple[ProtectedSnapshot, ProfileSelectionPlan]:
        """Read-only review of the exact healthy selection and existing stage lock."""
        selector = self._selector()
        selected, slot_id, profile_id = self._read_selection(selector)
        stage = self._stage(slot_id)
        protected_state_store._check_path(stage.lock_path)
        if not stage.lock_path.is_file():
            raise DataStoreError("Selected protected profile lock is missing; review recovery.")
        reviewed = self._review_stage(slot_id)
        if reviewed.profile_id != profile_id or not reviewed.ready:
            raise DataStoreError("Selected protected stage is not ready.")
        if selector.load(existing_lock_only=True) != selected:
            raise DataStoreError("Protected selection changed; inspect it again.")
        return selected, reviewed

    def review_selected_backup(self, destination: Path) -> SelectedBackupPlan:
        """Read-only review with all writers closed; never hold a lease over consent."""
        try:
            destination = self._backup_destination(destination)
            selected, reviewed = self._review_current_selection()
            if self._backup_destination(destination) != destination:
                raise DataStoreError("Backup destination changed; inspect it again.")
            return SelectedBackupPlan(
                selected.profile_id, selected.revision, reviewed, destination,
            )
        except OSError:
            raise DataStoreError("Protected backup review could not be completed.") from None

    def backup_selected(
        self, plan: SelectedBackupPlan, password: str, *, confirmed: bool,
    ) -> Path:
        """Publish only the reviewed version; active sessions and switches exclude it.

        Capture and encrypt the exact planned revision, then hold the stage
        lock across final review and no-clobber publication. Never alter the
        selector, source profile or inventory. Treat uncertain publication as
        review, not permission to remove the destination or automatically retry.
        """
        if confirmed is not True:
            raise DataStoreError("Confirm the reviewed encrypted backup.")
        if (
            type(plan) is not SelectedBackupPlan
            or type(plan.stage) is not ProfileSelectionPlan or not plan.stage.ready
        ):
            raise DataStoreError("Review the selected protected backup first.")
        if type(password) is not str or not 12 <= len(password) <= 1024:
            raise DataStoreError("Choose a backup password with 12 to 1024 characters.")
        try:
            selector = self._selector()
            selected, slot_id, profile_id = self._read_selection(selector)
            if (
                selected.profile_id != plan.selector_id
                or selected.revision != plan.selector_revision
                or slot_id != plan.stage.slot_id or profile_id != plan.stage.profile_id
            ):
                raise DataStoreError("Protected backup plan is stale; inspect again.")
            with self._activity():
                if self.review_selected_backup(plan.destination) != plan:
                    raise DataStoreError("Protected backup plan is stale; inspect again.")
                stage = self._stage(plan.stage.slot_id)
                envelope = _prepare_backup_envelope(
                    stage, password, expected_revision=plan.stage.revision,
                )
                with stage._locked_verified_snapshot(
                    expected_revision=plan.stage.revision,
                    expected_inventory=plan.stage.inventory,
                ) as snapshot:
                    if (
                        snapshot.profile_id != plan.stage.profile_id
                        or selector.load(existing_lock_only=True) != selected
                    ):
                        raise DataStoreError("Protected backup plan is stale; inspect again.")
                    destination = self._backup_destination(plan.destination)
                    if destination != plan.destination:
                        raise DataStoreError("Backup destination changed; inspect it again.")
                    return _publish_backup_envelope(destination, envelope)
        except OSError:
            raise DataStoreError("Protected backup could not be published.") from None

    def _restore_target(self, slot_id: UUID) -> Path:
        if not isinstance(slot_id, UUID):
            raise DataStoreError("Choose an explicit opaque restore slot.")
        root = self._root()
        if (root / RETIRED_DIRECTORY / (slot_id.hex + ".retired")).exists():
            raise DataStoreError("Restore slot was retired; choose a different slot.")
        slots = _safe_directory(root / SLOTS_DIRECTORY)
        target = slots / slot_id.hex
        if target.exists() or target.is_symlink() or target.is_junction():
            raise DataStoreError("Restore slot already exists; preserve it for review.")
        return target

    def _restore_source(self, source: Path) -> Path:
        canonical = self._external_backup_path(source)
        if not canonical.is_file():
            raise DataStoreError("Backup source is missing or unsafe.")
        return canonical

    @staticmethod
    def _restore_readiness(contents: dict[str, bytes]) -> tuple[int, int]:
        """Assess the authenticated logical archive without staging or resolving paths."""
        documents = validate_legacy_snapshot(contents)
        audio = {name: data for name, data in contents.items() if name.startswith("audio/")}
        validate_application_documents(documents, audio)
        history = json.loads(documents["patient_history.json"])
        unresolved = sum(
            1 for row in history["records"].get("voice", [])
            if row.get("audio_saved_path") is not None
            and not row["audio_saved_path"].startswith(AUDIO_REFERENCE_PREFIX)
        )
        invalid = 0
        for recording in audio.values():
            try:
                validate_recorded_wav(recording)
            except DataStoreError:
                invalid += 1
        return unresolved, invalid

    @staticmethod
    def _require_restore_password(password: str) -> None:
        # Reading old archives does not impose the current export minimum.
        if type(password) is not str or not 1 <= len(password) <= 1024:
            raise DataStoreError("Supply the archive password.")

    def review_restore_to_new_slot(
        self, source: Path, password: str, slot_id: UUID,
    ) -> SelectedRestorePlan:
        """Authenticate and review a portable archive, without creating any stage."""
        self._require_restore_password(password)
        try:
            root = self._root()
            source = self._restore_source(source)
            self._restore_target(slot_id)
            selected, current = self._review_current_selection()
            envelope = read_portable_envelope(source)
            contents = decode_portable_archive(envelope, password)
            unresolved, invalid = self._restore_readiness(contents)
            if self._root() != root or self._review_current_selection() != (selected, current):
                raise DataStoreError("Protected selection changed; inspect it again.")
            self._restore_target(slot_id)
            if (
                self._restore_source(source) != source
                or read_portable_envelope(source) != envelope
            ):
                raise DataStoreError("Backup source changed; inspect it again.")
            return SelectedRestorePlan(
                selected.profile_id, selected.revision, current, slot_id, root, source,
                hashlib.sha256(envelope).hexdigest(), len(envelope), unresolved, invalid,
            )
        except OSError:
            raise DataStoreError("Protected restore review could not be completed.") from None

    def restore_to_new_slot(
        self, plan: SelectedRestorePlan, password: str, *, confirmed: bool,
    ) -> ProfileSelectionPlan:
        """Stage exact reviewed bytes under the closed-session activity lease.

        Do not hold the current stage lock while building the independent new
        stage. Recheck current selection and archive before and after staging.
        Never select the result or delete a partial/uncertain stage.
        """
        if confirmed is not True:
            raise DataStoreError("Confirm the reviewed encrypted restore.")
        if (
            type(plan) is not SelectedRestorePlan
            or type(plan.current) is not ProfileSelectionPlan or not plan.ready
        ):
            raise DataStoreError("Resolve protected restore review issues before staging.")
        self._require_restore_password(password)
        try:
            if self._root() != plan.registry_root:
                raise DataStoreError("Protected restore registry differs; inspect it again.")
            selected, slot_id, profile_id = self._read_selection(self._selector())
            if (
                selected.profile_id != plan.selector_id
                or selected.revision != plan.selector_revision
                or slot_id != plan.current.slot_id or profile_id != plan.current.profile_id
            ):
                raise DataStoreError("Protected restore plan is stale; inspect again.")
            with self._activity():
                if self._review_current_selection() != (selected, plan.current):
                    raise DataStoreError("Protected restore plan is stale; inspect again.")
                target = self._restore_target(plan.target_slot_id)
                source = self._restore_source(plan.source)
                envelope = read_portable_envelope(source)
                if (
                    source != plan.source or len(envelope) != plan.archive_size
                    or hashlib.sha256(envelope).hexdigest() != plan.archive_sha256
                ):
                    raise DataStoreError("Backup source changed; inspect it again.")
                contents = decode_portable_archive(envelope, password)
                if self._restore_readiness(contents) != (0, 0):
                    raise DataStoreError("Resolve protected restore review issues before staging.")
                if (
                    self._root() != plan.registry_root
                    or self._review_current_selection() != (selected, plan.current)
                    or self._restore_target(plan.target_slot_id) != target
                    or self._restore_source(source) != source
                    or read_portable_envelope(source) != envelope
                ):
                    raise DataStoreError("Protected restore plan is stale; inspect again.")
                staged = stage_authenticated_snapshot(contents, target, self._protector)
                reviewed = self._review_stage(plan.target_slot_id)
                if (
                    not reviewed.ready or reviewed.profile_id == plan.current.profile_id
                    or reviewed.profile_id != staged.profile_id
                    or reviewed.revision != staged.revision
                    or snapshot_completed_stage(
                        self._stage(plan.target_slot_id), expected_revision=staged.revision,
                    ) != contents
                    or self._root() != plan.registry_root
                    or self._review_current_selection() != (selected, plan.current)
                    or self._restore_source(source) != source
                    or read_portable_envelope(source) != envelope
                ):
                    raise DataStoreError("Restore could not be verified; preserve the new stage.")
                return reviewed
        except OSError:
            raise DataStoreError(
                "Protected restore could not be completed; preserve the stage."
            ) from None

    def review_inactive_deletion(self, slot_id: UUID) -> InactiveDeletionPlan:
        """Review one complete inactive slot; never delete or retire during review."""
        try:
            root = self._root()
            selected, current = self._review_current_selection()
            if not isinstance(slot_id, UUID) or slot_id == current.slot_id:
                raise DataStoreError("Choose a different inactive protected slot.")
            store = self._stage(slot_id)
            protected_state_store._check_path(store.lock_path)
            if not store.lock_path.is_file():
                raise DataStoreError("Inactive protected slot lock is missing; review recovery.")
            target = self._review_stage(slot_id)
            entries = review_deletion_entries(store, target.inventory)
            plan = InactiveDeletionPlan(
                root, selected.profile_id, selected.revision, current, target, entries,
            )
            if not plan.ready:
                raise DataStoreError("Protected deletion requires a different ready inactive slot.")
            if self._review_current_selection() != (selected, current) or self._root() != root:
                raise DataStoreError("Protected selection changed; inspect it again.")
            return plan
        except OSError:
            raise DataStoreError("Protected deletion review could not be completed.") from None

    def _publish_retirement(self, root: Path, slot_id: UUID) -> Path:
        """No-clobber persistent empty marker before any destructive operation."""
        directory = root / RETIRED_DIRECTORY
        directory.mkdir(mode=0o700, exist_ok=True)
        directory = _safe_retirement_directory(directory)
        marker = directory / (slot_id.hex + ".retired")
        # An empty file is the entire non-sensitive history marker. Even an
        # interrupted publication after creation is evidence, never a retry token.
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        _require_retired_marker(marker)
        return marker

    def delete_inactive_slot(self, plan: InactiveDeletionPlan, *, confirmed: bool) -> None:
        """Retire, then unlink only reviewed inactive encrypted profile entries.

        Closed writers and outer activity ownership are mandatory. Once a
        retirement marker is published no registry API may reuse that slot,
        even if the bounded removal stops partway through. No automatic retry,
        selected deletion, backup removal or secure erase guarantee.
        """
        if confirmed is not True:
            raise DataStoreError("Confirm the reviewed inactive profile deletion.")
        if (
            type(plan) is not InactiveDeletionPlan
            or type(plan.current) is not ProfileSelectionPlan
            or type(plan.target) is not ProfileSelectionPlan or not plan.ready
        ):
            raise DataStoreError("Review a different ready inactive slot before deletion.")
        retirement_attempted = False
        try:
            if self._root() != plan.registry_root:
                raise DataStoreError("Protected deletion registry differs; inspect it again.")
            selector = self._selector()
            selected, slot_id, profile_id = self._read_selection(selector)
            if (
                selected.profile_id != plan.selector_id
                or selected.revision != plan.selector_revision
                or slot_id != plan.current.slot_id or profile_id != plan.current.profile_id
                or slot_id == plan.target.slot_id or profile_id == plan.target.profile_id
            ):
                raise DataStoreError("Protected deletion plan is stale; inspect again.")
            with self._activity():
                reviewed = self.review_inactive_deletion(plan.target.slot_id)
                if reviewed != plan:
                    raise DataStoreError("Protected deletion plan is stale; inspect again.")
                store = self._stage(reviewed.target.slot_id)
                with store._locked_verified_snapshot(
                    expected_revision=reviewed.target.revision,
                    expected_inventory=reviewed.target.inventory,
                ) as snapshot:
                    if (
                        snapshot.profile_id != reviewed.target.profile_id
                        or selector.load(existing_lock_only=True) != selected
                        or self._root() != reviewed.registry_root
                        or review_deletion_entries(store, reviewed.target.inventory)
                        != reviewed.entries
                    ):
                        raise DataStoreError("Protected deletion plan is stale; inspect again.")
                    retirement_attempted = True
                    marker = self._publish_retirement(
                        reviewed.registry_root, reviewed.target.slot_id,
                    )
                    remove_reviewed_payload(store, reviewed.entries)
                # Windows cannot unlink a file held by the target's OS lock.
                # The outer gate and persistent marker continue to exclude
                # cooperating operations until final removal and verification.
                finish_reviewed_deletion(store, reviewed.entries)
                _require_retired_marker(marker)
                if (
                    store.path.parent.exists() or store.path.parent.is_symlink()
                    or store.path.parent.is_junction()
                    or self._review_current_selection() != (selected, reviewed.current)
                ):
                    raise DataStoreError("Protected deletion could not be verified.")
        except (OSError, DataStoreError) as exc:
            if retirement_attempted:
                raise DataStoreError(
                    "Deletion incomplete or uncertain; preserve retired-slot evidence."
                ) from None
            if isinstance(exc, DataStoreError):
                raise
            raise DataStoreError("Protected deletion could not be completed.") from None

    def review_selected_deletion(self) -> SelectedDeletionPlan:
        """Review the exact selected complete slot, with all writers closed."""
        try:
            root = self._root()
            selected, current = self._review_current_selection()
            store = self._stage(current.slot_id)
            entries = review_deletion_entries(store, current.inventory)
            plan = SelectedDeletionPlan(
                root, selected.profile_id, selected.revision, current, entries,
            )
            if (
                not plan.ready or self._review_current_selection() != (selected, current)
                or self._root() != root
            ):
                raise DataStoreError("Protected selected deletion review is stale.")
            return plan
        except OSError:
            raise DataStoreError(
                "Protected selected deletion review could not be completed."
            ) from None

    def delete_selected_slot(self, plan: SelectedDeletionPlan, *, confirmed: bool) -> None:
        """Retire and remove the selected slot without selecting or creating another.

        Preserve the authenticated selector (only opaque identities) and its
        history. After retirement, opening this registry fails closed even when
        another ready profile exists. A partial removal blocks re-entry.
        """
        if confirmed is not True:
            raise DataStoreError("Confirm deletion of the reviewed selected profile.")
        if (
            type(plan) is not SelectedDeletionPlan
            or type(plan.target) is not ProfileSelectionPlan or not plan.ready
        ):
            raise DataStoreError("Review the selected complete profile before deletion.")
        retirement_attempted = False
        try:
            if self._root() != plan.registry_root:
                raise DataStoreError("Protected deletion registry differs; inspect it again.")
            selector = self._selector()
            selected, slot_id, profile_id = self._read_selection(selector)
            if (
                selected.profile_id != plan.selector_id
                or selected.revision != plan.selector_revision
                or slot_id != plan.target.slot_id or profile_id != plan.target.profile_id
            ):
                raise DataStoreError("Protected selected deletion plan is stale; inspect again.")
            with self._activity():
                reviewed = self.review_selected_deletion()
                if reviewed != plan:
                    raise DataStoreError(
                        "Protected selected deletion plan is stale; inspect again."
                    )
                store = self._stage(slot_id)
                with store._locked_verified_snapshot(
                    expected_revision=reviewed.target.revision,
                    expected_inventory=reviewed.target.inventory,
                ) as snapshot:
                    if (
                        snapshot.profile_id != profile_id
                        or selector.load(existing_lock_only=True) != selected
                        or self._root() != reviewed.registry_root
                        or review_deletion_entries(store, reviewed.target.inventory)
                        != reviewed.entries
                    ):
                        raise DataStoreError("Protected selected deletion plan is stale.")
                    retirement_attempted = True
                    marker = self._publish_retirement(reviewed.registry_root, slot_id)
                    remove_reviewed_payload(store, reviewed.entries)
                finish_reviewed_deletion(store, reviewed.entries)
                _require_retired_marker(marker)
                former, evidence = self._retired_selection()
                if (
                    former != selected or evidence.slot_id != slot_id
                    or evidence.profile_id != profile_id
                ):
                    raise DataStoreError("Protected selected deletion could not be verified.")
        except (OSError, DataStoreError) as exc:
            if retirement_attempted:
                raise DataStoreError(
                    "Selected deletion incomplete or uncertain; preserve retired-slot evidence."
                ) from None
            if isinstance(exc, DataStoreError):
                raise
            raise DataStoreError("Protected selected deletion could not be completed.") from None

    def _retired_selection(self) -> tuple[ProtectedSnapshot, RetiredSelectionEvidence]:
        """Require authenticated former selector, safe marker and absent former slot."""
        root = self._root()
        selector = self._selector()
        selected, slot_id, profile_id = self._read_selection(selector)
        identity = _retired_marker_identity(root, slot_id)
        if identity is None or not _slot_absent(root, slot_id):
            raise DataStoreError("Selected retirement is absent or uncertain; preserve evidence.")
        if (
            self._root() != root or selector.load(existing_lock_only=True) != selected
            or _retired_marker_identity(root, slot_id) != identity
            or not _slot_absent(root, slot_id)
        ):
            raise DataStoreError("Selected retirement history changed; review again.")
        return selected, RetiredSelectionEvidence(
            root, selected.profile_id, selected.revision, slot_id, profile_id, identity,
        )

    def review_retired_selection(self) -> RetiredSelectionEvidence:
        """Read-only observation of a retired selection with no remaining slot."""
        try:
            return self._retired_selection()[1]
        except OSError:
            raise DataStoreError("Selected retirement could not be inspected.") from None

    def stage_fresh_after_retirement(
        self, former: RetiredSelectionEvidence, slot_id: UUID, *, confirmed: bool,
    ) -> ProfileSelectionPlan:
        """Deliberately stage a blank new slot; the former selector stays unchanged."""
        if confirmed is not True:
            raise DataStoreError("Confirm creation after selected profile retirement.")
        if type(former) is not RetiredSelectionEvidence:
            raise DataStoreError("Review the retired selection before creating a profile.")
        try:
            if self.review_retired_selection() != former:
                raise DataStoreError("Selected retirement history changed; review again.")
            with self._activity():
                if self.review_retired_selection() != former:
                    raise DataStoreError("Selected retirement history changed; review again.")
                target = self._restore_target(slot_id)
                staged = stage_fresh_profile(target, self._protector)
                reviewed = self.review_after_retirement(slot_id)
                if (
                    reviewed.former != former or not reviewed.ready
                    or reviewed.target.profile_id != staged.profile_id
                    or reviewed.target.revision != staged.revision
                ):
                    raise DataStoreError("Fresh protected stage differs; preserve it for review.")
                return reviewed.target
        except OSError:
            raise DataStoreError(
                "Fresh protected stage uncertain; preserve it for review."
            ) from None

    def review_after_retirement(self, slot_id: UUID) -> AfterRetirementPlan:
        """Review a different ready slot after explicit retirement, never select it."""
        try:
            selected, former = self._retired_selection()
            if not isinstance(slot_id, UUID) or slot_id == former.slot_id:
                raise DataStoreError("Choose a different protected slot after retirement.")
            store = self._stage(slot_id)
            protected_state_store._check_path(store.lock_path)
            if not store.lock_path.is_file():
                raise DataStoreError("Protected target slot lock is missing; review recovery.")
            target = self._review_stage(slot_id)
            plan = AfterRetirementPlan(former, target)
            if not plan.ready or self._retired_selection() != (selected, former):
                raise DataStoreError("Protected post-retirement review is stale or not ready.")
            return plan
        except OSError:
            raise DataStoreError(
                "Protected post-retirement review could not be completed."
            ) from None

    def select_after_retirement(self, plan: AfterRetirementPlan, *, confirmed: bool) -> None:
        """CAS-select only the reviewed target after absent retired selection.

        The original retirement marker stays. No fallback or automatic retry.
        """
        if confirmed is not True:
            raise DataStoreError("Confirm selection after the reviewed retirement.")
        if (
            type(plan) is not AfterRetirementPlan
            or type(plan.former) is not RetiredSelectionEvidence
            or type(plan.target) is not ProfileSelectionPlan or not plan.ready
        ):
            raise DataStoreError("Review the replacement profile before selection.")
        try:
            if self.review_retired_selection() != plan.former:
                raise DataStoreError("Selected retirement history changed; review again.")
            with self._activity():
                if self.review_after_retirement(plan.target.slot_id) != plan:
                    raise DataStoreError("Protected post-retirement selection plan is stale.")
                stage = self._stage(plan.target.slot_id)
                selector = self._selector()
                with stage._locked_verified_snapshot(
                    expected_revision=plan.target.revision,
                    expected_inventory=plan.target.inventory,
                ) as snapshot:
                    selected, former = self._retired_selection()
                    if former != plan.former or snapshot.profile_id != plan.target.profile_id:
                        raise DataStoreError("Protected post-retirement selection plan is stale.")
                    committed = selector.save(
                        {
                            "format": _FORMAT,
                            "slot_id": plan.target.slot_id.hex,
                            "profile_id": plan.target.profile_id.hex,
                        },
                        expected_revision=selected.revision,
                    )
                    if selector.load(existing_lock_only=True) != committed:
                        raise DataStoreError("Selection could not be verified; preserve evidence.")
                self.open_selected()
                if (
                    selector.load(existing_lock_only=True) != committed
                    or _retired_marker_identity(former.registry_root, former.slot_id)
                    != former.marker_identity
                    or not _slot_absent(former.registry_root, former.slot_id)
                ):
                    raise DataStoreError("Selection could not be verified; preserve evidence.")
        except OSError:
            raise DataStoreError(
                "Post-retirement selection uncertain; preserve evidence."
            ) from None

    def open_selected(self) -> ProtectedApplicationRepository:
        """Open only the authenticated selected slot with all writers closed.

        For an active application use open_selected_session instead. This
        isolated API does not acquire a process-lifetime activity lock.
        The marker binds stable stage identity, not its changing state revision.
        Missing/unreadable/invalid selector, key, slot or incomplete stage is
        a recovery condition, including when there are other valid stages.
        """
        selector = self._selector()
        selected, slot_id, profile_id = self._read_selection(selector)
        store = self._stage(slot_id)
        # A completed stage was published under an existing lock. A missing
        # lock is evidence to review, not something startup should manufacture.
        protected_state_store._check_path(store.lock_path)
        if not store.lock_path.is_file():
            raise DataStoreError("Selected protected profile lock is missing; review recovery.")
        plan = self._review_stage(slot_id)
        if plan.profile_id != profile_id or not plan.ready:
            raise DataStoreError("Selected protected profile identity or readiness differs.")
        repository = ProtectedApplicationRepository(store)
        final = store.load()
        if (
            final.profile_id != profile_id or final.revision != plan.revision
            or selector.load(existing_lock_only=True) != selected
        ):
            raise DataStoreError("Protected selection or stage changed while opening; retry.")
        return repository

    @contextmanager
    def open_selected_session(
        self, *, expected_selection: ProtectedSnapshot | None = None,
    ) -> Iterator[ProtectedApplicationRepository]:
        """Hold the registry activity lease for an explicitly selected session.

        Reject missing/unauthenticated marker history before creating any
        coordination file. Recheck the exact selector after obtaining the
        activity lock; do not silently switch to a different profile.
        The caller must stop and join every service worker and callback before
        leaving the context. No legacy fallback or automatic recovery.
        """
        selector = self._selector()
        selected, _, _ = self._read_selection(selector)
        if expected_selection is not None and selected != expected_selection:
            raise DataStoreError("Reviewed selection changed; do not open a different profile.")
        with self._activity():
            if selector.load(existing_lock_only=True) != selected:
                raise DataStoreError("Protected selection changed; inspect it again.")
            repository = self.open_selected()
            try:
                if selector.load(existing_lock_only=True) != selected:
                    raise DataStoreError("Protected selection changed; inspect it again.")
                repository._bind_registry_session(self._root())
                yield repository
            finally:
                repository._close_session()
