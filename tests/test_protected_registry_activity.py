"""Synthetic tests for the explicit protected registry activity lease."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import wave
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet, InvalidToken

import config.theme as theme
from config.protected_preferences import ProtectedPreferences, ProtectedPreferencesStore
from config.runtime_preferences import (
    get_active_protected_preferences,
    protected_runtime_preferences,
)
from core import protected_profile_selection, protected_startup, protected_state_store
from core.legacy_profile_migration import stage_fresh_profile
from core.protected_backup import make_archive, make_portable_archive, read_portable_archive
from core.protected_deletion import DeletionEntry
from core.protected_profile_backup import snapshot_completed_stage
from core.protected_profile_selection import (
    ACTIVITY_LOCK,
    RETIRED_DIRECTORY,
    SELECTION_FILE,
    SLOTS_DIRECTORY,
    ProtectedProfileSelection,
    SelectionCondition,
)
from core.protected_repository import ProtectedApplicationRepository
from core.protected_startup import (
    ProtectedSessionOutcome,
    ProtectedStartupRoute,
    prepare_protected_startup,
    run_bounded_protected_app_session,
    run_protected_app_session,
)
from core.service import AppService
from utils import DataStoreError


class _SyntheticProtector:
    """Ephemeral test-only key wrapping, not a platform key protector."""

    def __init__(self) -> None:
        self._cipher = Fernet(Fernet.generate_key())

    def wrap(self, key: bytes) -> bytes:
        return self._cipher.encrypt(key)

    def unwrap(self, wrapped: bytes) -> bytes:
        try:
            return self._cipher.decrypt(wrapped)
        except InvalidToken:
            raise DataStoreError("Synthetic unwrap failed.") from None


def _registry(
    root: Path, *, selected: bool = True,
) -> tuple[ProtectedProfileSelection, UUID, _SyntheticProtector]:
    (root / SLOTS_DIRECTORY).mkdir(parents=True)
    protector, slot = _SyntheticProtector(), uuid4()
    registry = ProtectedProfileSelection(root, protector)
    plan = registry.stage_fresh_initial(slot, confirmed=True)
    if selected:
        registry.select_initial(plan, confirmed=True)
    return registry, slot, protector


def _bytes(root: Path) -> dict[Path, bytes | None]:
    # Do not read the lock byte range in Windows while it is held.
    return {
        path.relative_to(root): (
            (b"" if path.name == ACTIVITY_LOCK else path.read_bytes())
            if path.is_file() else None
        )
        for path in root.rglob("*")
    }


def test_session_blocks_second_session_and_switch_until_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "registry"
    registry, first, protector = _registry(root)
    target = uuid4()
    stage_fresh_profile(root / SLOTS_DIRECTORY / target.hex, protector)
    peer = ProtectedProfileSelection(root, protector)
    plan = peer.review_reselection(target)
    marker = root / SELECTION_FILE
    before = _bytes(root)
    monkeypatch.setattr(protected_state_store, "_LOCK_SECONDS", 0.05)
    with registry.open_selected_session() as repository:
        assert repository._profile_id == registry._stage(first).load().profile_id
        with pytest.raises(DataStoreError, match="locked"):
            with peer.open_selected_session():
                pytest.fail("A second protected application session opened.")
        with pytest.raises(DataStoreError, match="locked"):
            peer.reselect(plan, confirmed=True)
        assert _bytes(root) == before
        state = repository.load()
        state["profile"]["first_name"] = "synthetic-session-only"
        repository.save(state)
        assert marker.read_bytes() == before[Path(SELECTION_FILE)]
    with pytest.raises(DataStoreError, match="session is closed"):
        repository.load()
    with pytest.raises(DataStoreError, match="session is closed"):
        repository.voice_privacy()
    peer.reselect(peer.review_reselection(target), confirmed=True)
    with peer.open_selected_session() as second:
        assert second._profile_id == peer._stage(target).load().profile_id
        assert second.load()["profile"]["first_name"] != "synthetic-session-only"


def test_session_releases_after_exception(tmp_path: Path) -> None:
    registry, _, _ = _registry(tmp_path / "registry")
    escaped: ProtectedApplicationRepository | None = None
    with pytest.raises(RuntimeError, match="synthetic"):
        with registry.open_selected_session() as repository:
            escaped = repository
            raise RuntimeError("synthetic application failure")
    assert escaped is not None
    with pytest.raises(DataStoreError, match="session is closed"):
        escaped.load()
    with registry.open_selected_session() as next_repository:
        assert next_repository.load()["profile"]["onboarding_completed"] is False


@pytest.mark.parametrize("operation", ["initial", "missing", "corrupt"])
def test_all_selector_publications_use_outer_activity_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    root = tmp_path / "registry"
    registry, slot, _ = _registry(root, selected=operation != "initial")
    marker = root / SELECTION_FILE
    if operation == "initial":
        initial = registry.review_initial(slot)
        publish = partial(registry.select_initial, initial, confirmed=True)
    elif operation == "missing":
        marker.unlink()
        missing = registry.review_missing_recovery(slot)
        publish = partial(registry.recover_missing_selection, missing, confirmed=True)
    else:
        marker.write_bytes(marker.read_bytes()[:6])
        corrupt = registry.review_corrupt_recovery(slot)
        publish = partial(registry.recover_corrupt_selection, corrupt, confirmed=True)

    monkeypatch.setattr(protected_state_store, "_LOCK_SECONDS", 0.05)
    with registry._activity():
        before = _bytes(root)
        with pytest.raises(DataStoreError, match="locked"):
            publish()
        assert _bytes(root) == before
    publish()
    with registry.open_selected_session() as repository:
        assert repository._profile_id == registry._stage(slot).load().profile_id


def test_session_does_not_create_unknown_selection_history(tmp_path: Path) -> None:
    root = tmp_path / "registry"
    (root / SLOTS_DIRECTORY).mkdir(parents=True)
    registry = ProtectedProfileSelection(root, _SyntheticProtector())
    before = _bytes(root)
    with pytest.raises(DataStoreError):
        with registry.open_selected_session():
            pytest.fail("An empty registry opened an application session.")
    assert _bytes(root) == before
    assert registry.inspect_selection() is SelectionCondition.EMPTY_WITHOUT_HISTORY_EVIDENCE
    assert not (root / ACTIVITY_LOCK).exists()
    assert not (root / (SELECTION_FILE + ".lock")).exists()


def test_activity_file_alone_is_not_pristine_history(tmp_path: Path) -> None:
    root = tmp_path / "registry"
    (root / SLOTS_DIRECTORY).mkdir(parents=True)
    (root / ACTIVITY_LOCK).touch()
    registry = ProtectedProfileSelection(root, _SyntheticProtector())
    before = _bytes(root)
    assert registry.inspect_selection() is SelectionCondition.HISTORY_AMBIGUOUS
    with pytest.raises(DataStoreError):
        registry.stage_fresh_initial(uuid4(), confirmed=True)
    assert _bytes(root) == before


def test_session_refuses_missing_historical_lock_without_creating_activity(
    tmp_path: Path,
) -> None:
    root = tmp_path / "registry"
    registry, _, _ = _registry(root)
    (root / ACTIVITY_LOCK).unlink()
    (root / (SELECTION_FILE + ".lock")).unlink()
    before = _bytes(root)
    assert registry.inspect_selection() is SelectionCondition.HISTORY_AMBIGUOUS
    with pytest.raises(DataStoreError):
        with registry.open_selected_session():
            pytest.fail("A registry without historical lock opened a session.")
    assert _bytes(root) == before


def test_session_supports_old_selected_registry_without_legacy_writes(tmp_path: Path) -> None:
    root = tmp_path / "registry"
    registry, _, _ = _registry(root)
    activity = root / ACTIVITY_LOCK
    activity.unlink()  # Synthetic old registry created before this lock existed.
    before = _bytes(root)
    assert registry.inspect_selection() is SelectionCondition.AUTHENTICATED_MARKER
    assert _bytes(root) == before
    with registry.open_selected_session() as repository:
        assert repository.load()["profile"]["onboarding_completed"] is False
    assert activity.is_file() and activity.read_bytes() == b""
    assert _bytes(root) == {**before, Path(ACTIVITY_LOCK): b""}


def test_unsafe_activity_path_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "registry"
    registry, _, _ = _registry(root)
    activity = root / ACTIVITY_LOCK
    activity.unlink()
    activity.mkdir()
    before = _bytes(root)
    assert registry.inspect_selection() is SelectionCondition.UNAVAILABLE
    with pytest.raises(DataStoreError):
        with registry.open_selected_session():
            pytest.fail("An unsafe activity lock opened a session.")
    assert _bytes(root) == before


def test_registry_activity_lock_is_shared_with_another_process(tmp_path: Path) -> None:
    root = tmp_path / "registry"
    registry, _, _ = _registry(root)
    source = Path(__file__).resolve().parents[1] / "src"
    code = '''
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from core import protected_state_store as store
from utils import DataStoreError
store._LOCK_SECONDS = 0.05
try:
    with store._exclusive_lock(Path(sys.argv[1]), create=False):
        pass
except DataStoreError as exc:
    raise SystemExit(3 if "locked" in str(exc) else 4)
'''
    command = [sys.executable, "-c", code, str(root / ACTIVITY_LOCK), str(source)]
    with registry.open_selected_session():
        busy = subprocess.run(command, timeout=30, check=False, capture_output=True)
        assert busy.returncode == 3, busy.stderr
    available = subprocess.run(command, timeout=30, check=False, capture_output=True)
    assert available.returncode == 0, available.stderr


def test_protected_app_runner_scopes_service_and_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "registry"
    registry, _, protector = _registry(root)
    peer = ProtectedProfileSelection(root, protector)
    contacts = tmp_path / "synthetic-contacts.json"
    contacts.write_text("[]", encoding="utf-8")
    marker_before = (root / SELECTION_FILE).read_bytes()
    observed: list[AppService] = []

    def no_legacy(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Protected runner must not resolve legacy service, privacy or contacts.")

    monkeypatch.setattr("core.service.StateRepository", no_legacy)
    monkeypatch.setattr("core.service.VoicePrivacyService", no_legacy)
    monkeypatch.setattr("core.service.get_contacts_path", no_legacy)
    monkeypatch.setattr("core.context.get_app_service", no_legacy)
    monkeypatch.setattr(protected_state_store, "_LOCK_SECONDS", 0.05)

    def run(service: AppService) -> None:
        observed.append(service)  # Deliberately retain test reference to verify invalidation.
        assert isinstance(service.repository, ProtectedApplicationRepository)
        assert service.contacts_path == contacts
        assert service.needs_onboarding()
        with pytest.raises(DataStoreError, match="locked"):
            with peer.open_selected_session():
                pytest.fail("Activity lease not held throughout the application callback.")
        state = service.get_state()
        state["profile"]["first_name"] = "synthetic-app-session"
        service.repository.save(state)

    assert run_protected_app_session(registry, run, contacts_path=contacts) is None
    assert len(observed) == 1
    with pytest.raises(DataStoreError, match="session is closed"):
        observed[0].get_state()
    assert (root / SELECTION_FILE).read_bytes() == marker_before
    with peer.open_selected_session() as repository:
        assert repository.load()["profile"]["first_name"] == "synthetic-app-session"


@pytest.mark.parametrize("failure", ["construct", "callback"])
def test_protected_app_runner_releases_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    registry, _, _ = _registry(tmp_path / "registry")
    repositories: list[ProtectedApplicationRepository] = []

    def fail_constructor(
        *, repository: ProtectedApplicationRepository, **_kwargs: object,
    ) -> AppService:
        repositories.append(repository)
        raise RuntimeError("synthetic application failure")

    def fail_callback(service: AppService) -> None:
        assert failure == "callback"
        assert isinstance(service.repository, ProtectedApplicationRepository)
        repositories.append(service.repository)
        raise RuntimeError("synthetic application failure")

    if failure == "construct":
        monkeypatch.setattr("core.service.AppService", fail_constructor)
    with pytest.raises(RuntimeError, match="synthetic application failure"):
        run_protected_app_session(
            registry, fail_callback, contacts_path=tmp_path / "synthetic-contacts.json",
        )
    assert len(repositories) == 1
    with pytest.raises(DataStoreError, match="session is closed"):
        repositories[0].load()
    with registry.open_selected_session() as repository:
        assert repository.load()["profile"]["onboarding_completed"] is False


def test_protected_app_runner_rejects_empty_registry_before_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "registry"
    (root / SLOTS_DIRECTORY).mkdir(parents=True)
    registry = ProtectedProfileSelection(root, _SyntheticProtector())
    before = _bytes(root)

    def unexpected(*_args: object, **_kwargs: object) -> None:
        pytest.fail("No service or callback is allowed without authenticated selection.")

    monkeypatch.setattr("core.service.AppService", unexpected)
    with pytest.raises(DataStoreError):
        run_protected_app_session(registry, unexpected, contacts_path=tmp_path / "contacts.json")
    assert _bytes(root) == before


class _UnformattableError(RuntimeError):
    def __str__(self) -> str:
        raise AssertionError("The protected entry must not format this exception.")


@pytest.mark.parametrize(
    "failure", ["none", "open", "construct", "callback", "interrupt", "exit", "release", "scope"],
)
def test_bounded_entry_wraps_lease_and_all_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], failure: str,
) -> None:
    registry, _, protector = _registry(tmp_path / "registry")
    prefs_dir = tmp_path / "preferences"
    prefs_dir.mkdir()
    store = ProtectedPreferencesStore(prefs_dir)
    preferences = ProtectedPreferences(language="en", record_duration_sec=15)
    store.save(store.load(), preferences)
    snapshot = store.load()
    contacts = tmp_path / "contacts.json"
    contacts.write_text("[]", encoding="utf-8")
    seen: list[tuple[str, ProtectedPreferences | None]] = []
    repositories: list[ProtectedApplicationRepository] = []
    original_session = registry.open_selected_session

    @contextmanager
    def observed_session() -> Iterator[ProtectedApplicationRepository]:
        seen.append(("open", get_active_protected_preferences()))
        if failure == "open":
            raise _UnformattableError()
        try:
            with original_session() as repository:
                repositories.append(repository)
                yield repository
        finally:
            seen.append(("release", get_active_protected_preferences()))
        if failure == "release":
            raise _UnformattableError()

    @contextmanager
    def broken_scope(prefs: ProtectedPreferences) -> Iterator[None]:
        with protected_runtime_preferences(prefs):
            yield
        seen.append(("scope-exit", get_active_protected_preferences()))
        raise _UnformattableError()

    def construct(*_args: object, **_kwargs: object) -> AppService:
        seen.append(("construct", get_active_protected_preferences()))
        raise _UnformattableError()

    def run(service: AppService) -> None:
        seen.append(("callback", get_active_protected_preferences()))
        assert service.contacts_path == contacts
        assert service.needs_onboarding()
        if failure == "callback":
            raise _UnformattableError()
        if failure == "interrupt":
            raise KeyboardInterrupt("synthetic private interruption")
        if failure == "exit":
            raise SystemExit("synthetic private exit")

    monkeypatch.setattr(registry, "open_selected_session", observed_session)
    if failure == "construct":
        monkeypatch.setattr("core.service.AppService", construct)
    if failure == "scope":
        monkeypatch.setattr(protected_startup, "protected_runtime_preferences", broken_scope)
    outcome = run_bounded_protected_app_session(
        registry, run, contacts_path=contacts, preferences_store=store,
    )
    expected_outcome = (
        ProtectedSessionOutcome.COMPLETED if failure == "none" else ProtectedSessionOutcome.FAILED
    )
    assert outcome is expected_outcome
    expected: list[tuple[str, ProtectedPreferences | None]] = [("open", preferences)]
    if failure != "open":
        expected.extend([
            ("construct" if failure == "construct" else "callback", preferences),
            ("release", preferences),
        ])
    if failure == "scope":
        expected.append(("scope-exit", None))
    assert seen == expected
    assert get_active_protected_preferences() is None
    assert store.load() == snapshot
    for repo in repositories:
        with pytest.raises(DataStoreError, match="session is closed"):
            repo.load()
    with ProtectedProfileSelection(registry.root, protector).open_selected_session() as peer:
        assert peer.load()["profile"]["onboarding_completed"] is False
    output = capsys.readouterr()
    assert output.out == output.err == ""


@pytest.mark.parametrize("failure", ["preferences", "theme", "nested"])
def test_bounded_entry_refuses_before_registry_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    root = tmp_path / "registry"
    registry, _, _ = _registry(root)
    prefs_dir = tmp_path / "preferences"
    prefs_dir.mkdir()
    store = ProtectedPreferencesStore(prefs_dir)
    if failure == "preferences":
        store.path.write_text("synthetic-invalid-preferences", encoding="utf-8")
    if failure == "theme":
        def fail_refresh() -> None:
            raise _UnformattableError()

        monkeypatch.setattr(theme, "refresh_theme", fail_refresh)
    before = _bytes(root)
    attempted: list[str] = []

    def unexpected(*_args: object, **_kwargs: object) -> None:
        attempted.append("unexpected")
        raise AssertionError("Must refuse before registry entry and callback.")

    monkeypatch.setattr(registry, "open_selected_session", unexpected)

    def attempt() -> ProtectedSessionOutcome:
        return run_bounded_protected_app_session(
            registry, unexpected, contacts_path=tmp_path / "contacts.json",
            preferences_store=store,
        )

    if failure == "nested":
        outer = ProtectedPreferences(language="en")
        with protected_runtime_preferences(outer):
            assert attempt() is ProtectedSessionOutcome.FAILED
            assert get_active_protected_preferences() is outer
    else:
        assert attempt() is ProtectedSessionOutcome.FAILED
    assert get_active_protected_preferences() is None
    assert attempted == []
    assert _bytes(root) == before
    if failure == "preferences":
        assert store.path.read_text(encoding="utf-8") == "synthetic-invalid-preferences"


_BACKUP_PASSWORD = "synthetic-only-backup-password"


def test_selected_backup_roundtrip_owns_activity_and_stage_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "registry"
    registry, slot, protector = _registry(root)
    peer = ProtectedProfileSelection(root, protector)
    destination = tmp_path / "synthetic.ttbackup"
    audio = BytesIO()
    with wave.open(audio, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(8000)
        stream.writeframes(b"\x00\x00\x01\x00" * 250)
    with registry.open_selected_session() as repository:
        state = repository.load()
        state["profile"]["first_name"] = "synthetic-backup-only"
        repository.save(state)
        repository.append_recording(audio.getvalue())
    store = registry._stage(slot)
    expected = snapshot_completed_stage(store)
    before = _bytes(root)
    plan = registry.review_selected_backup(destination)
    assert _bytes(root) == before and not destination.exists()
    assert str(destination) not in repr(plan)
    monkeypatch.setattr(protected_state_store, "_LOCK_SECONDS", 0.05)
    publish = protected_profile_selection._publish_backup_envelope
    observed: list[bool] = []

    def checked_publish(path: Path, envelope: bytes) -> Path:
        with pytest.raises(DataStoreError, match="locked"):
            with peer.open_selected_session():
                pytest.fail("Backup must hold registry activity through publication.")
        with pytest.raises(DataStoreError, match="locked"):
            store.load()
        observed.append(True)
        return publish(path, envelope)

    monkeypatch.setattr(protected_profile_selection, "_publish_backup_envelope", checked_publish)
    assert registry.backup_selected(plan, _BACKUP_PASSWORD, confirmed=True) == destination
    assert observed == [True]
    assert read_portable_archive(destination, _BACKUP_PASSWORD) == expected
    assert b"synthetic-backup-only" not in destination.read_bytes()
    assert {path.name for path in tmp_path.iterdir()} == {"registry", "synthetic.ttbackup"}
    assert _bytes(root) == before
    with peer.open_selected_session() as repository:
        assert repository.load()["profile"]["first_name"] == "synthetic-backup-only"


def test_selected_backup_refuses_cancel_busy_short_password_and_stale_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, _, protector = _registry(tmp_path / "registry")
    destination = tmp_path / "backup.ttbackup"
    plan = registry.review_selected_backup(destination)
    before = _bytes(registry.root)
    with pytest.raises(DataStoreError, match="Confirm"):
        registry.backup_selected(plan, _BACKUP_PASSWORD, confirmed=False)
    with pytest.raises(DataStoreError, match="password"):
        registry.backup_selected(plan, "short", confirmed=True)
    assert not destination.exists() and _bytes(registry.root) == before
    peer = ProtectedProfileSelection(registry.root, protector)
    monkeypatch.setattr(protected_state_store, "_LOCK_SECONDS", 0.05)
    with peer.open_selected_session() as repository:
        with pytest.raises(DataStoreError, match="locked"):
            registry.backup_selected(plan, _BACKUP_PASSWORD, confirmed=True)
        state = repository.load()
        state["profile"]["first_name"] = "synthetic-new-revision"
        repository.save(state)
    with pytest.raises(DataStoreError, match="stale"):
        registry.backup_selected(plan, _BACKUP_PASSWORD, confirmed=True)
    assert not destination.exists()


def test_selected_backup_refuses_changed_selection_and_occupied_destination(
    tmp_path: Path,
) -> None:
    registry, _, protector = _registry(tmp_path / "registry")
    target = uuid4()
    stage_fresh_profile(registry.root / SLOTS_DIRECTORY / target.hex, protector)
    destination = tmp_path / "backup.ttbackup"
    plan = registry.review_selected_backup(destination)
    destination.write_bytes(b"synthetic competing archive")
    with pytest.raises(DataStoreError, match="exists"):
        registry.backup_selected(plan, _BACKUP_PASSWORD, confirmed=True)
    assert destination.read_bytes() == b"synthetic competing archive"
    destination.unlink()
    registry.reselect(registry.review_reselection(target), confirmed=True)
    with pytest.raises(DataStoreError, match="stale"):
        registry.backup_selected(plan, _BACKUP_PASSWORD, confirmed=True)
    assert not destination.exists()


def test_selected_backup_refuses_changes_after_encryption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, slot, _ = _registry(tmp_path / "registry")
    destination = tmp_path / "backup.ttbackup"
    plan = registry.review_selected_backup(destination)
    prepare = protected_profile_selection._prepare_backup_envelope

    def change_after_prepare(
        store: protected_state_store.ProtectedStateStore, password: str, *,
        expected_revision: str | None = None,
    ) -> bytes:
        envelope = prepare(store, password, expected_revision=expected_revision)
        # Simulate a closed-stage writer which bypasses the outer activity API.
        original = store.load()
        store.save(original.state, expected_revision=original.revision)
        return envelope

    monkeypatch.setattr(
        protected_profile_selection, "_prepare_backup_envelope", change_after_prepare,
    )
    with pytest.raises(DataStoreError, match="changed"):
        registry.backup_selected(plan, _BACKUP_PASSWORD, confirmed=True)
    assert not destination.exists()
    assert registry._stage(slot).load().revision != plan.stage.revision
    with registry.open_selected_session():
        pass


def test_backup_review_refuses_internal_unsafe_and_missing_history_paths(tmp_path: Path) -> None:
    registry, slot, _ = _registry(tmp_path / "registry")
    for path in (
        Path("relative.ttbackup"),
        tmp_path / "wrong.extension",
        registry.root / "inside.ttbackup",
        registry.root / SLOTS_DIRECTORY / "inside.ttbackup",
    ):
        with pytest.raises(DataStoreError):
            registry.review_selected_backup(path)
    stage = registry._stage(slot)
    stage.lock_path.unlink()
    before = _bytes(registry.root)
    with pytest.raises(DataStoreError, match="lock is missing"):
        registry.review_selected_backup(tmp_path / "external.ttbackup")
    assert not stage.lock_path.exists() and _bytes(registry.root) == before


@pytest.mark.parametrize("version", [1, 2])
def test_reviewed_restore_roundtrip_is_inactive_and_holds_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int,
) -> None:
    registry, slot, protector = _registry(tmp_path / "registry")
    peer = ProtectedProfileSelection(registry.root, protector)
    audio = BytesIO()
    with wave.open(audio, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(8000)
        stream.writeframes(b"\x00\x00\x01\x00" * 250)
    with registry.open_selected_session() as repository:
        state = repository.load()
        state["profile"]["first_name"] = "synthetic-restore"
        repository.save(state)
        repository.append_recording(audio.getvalue())
    contents = snapshot_completed_stage(registry._stage(slot))
    backup = tmp_path / "synthetic.ttbackup"
    if version == 1:
        # Synthetic legacy fixture only; the restore implementation never writes plaintext.
        legacy = tmp_path / "synthetic-legacy"
        for name, value in contents.items():
            path = legacy / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value)
        backup.write_bytes(make_archive(legacy, _BACKUP_PASSWORD))
    else:
        backup.write_bytes(make_portable_archive(contents, _BACKUP_PASSWORD))
    ciphertext = backup.read_bytes()
    before = _bytes(registry.root)
    target_id = uuid4()
    target = registry.root / SLOTS_DIRECTORY / target_id.hex
    plan = registry.review_restore_to_new_slot(backup, _BACKUP_PASSWORD, target_id)
    assert plan.ready and not target.exists() and _bytes(registry.root) == before
    assert str(backup) not in repr(plan) and str(registry.root) not in repr(plan)
    assert _BACKUP_PASSWORD not in repr(plan) and "synthetic-restore" not in repr(plan)
    monkeypatch.setattr(protected_state_store, "_LOCK_SECONDS", 0.05)
    stage = protected_profile_selection.stage_authenticated_snapshot
    observed: list[bool] = []

    def checked_stage(
        snapshot: dict[str, bytes], destination: Path,
        key_protector: protected_state_store.ProfileKeyProtector,
    ) -> protected_state_store.ProtectedSnapshot:
        with pytest.raises(DataStoreError, match="locked"):
            with peer.open_selected_session():
                pytest.fail("The restore must own the outer activity lease.")
        observed.append(True)
        return stage(snapshot, destination, key_protector)

    monkeypatch.setattr(protected_profile_selection, "stage_authenticated_snapshot", checked_stage)
    result = registry.restore_to_new_slot(plan, _BACKUP_PASSWORD, confirmed=True)
    assert observed == [True] and result.ready and result.slot_id == target_id
    assert result.profile_id != plan.current.profile_id
    assert snapshot_completed_stage(registry._stage(target_id)) == contents
    assert backup.read_bytes() == ciphertext
    after = _bytes(registry.root)
    assert {path: after[path] for path in before} == before
    assert not list(target.rglob("patient_*.json")) and not list(target.rglob(".voice_metrics.key"))
    assert not list(target.rglob("*.wav"))
    assert registry.open_selected()._profile_id == plan.current.profile_id
    # Selecting the restored profile is another separately reviewed action.
    switch = registry.review_reselection(target_id)
    assert switch.ready and switch.target == result


def test_reviewed_restore_refuses_cancel_busy_wrong_password_changed_archive_and_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, slot, protector = _registry(tmp_path / "registry")
    backup = tmp_path / "synthetic.ttbackup"
    backup.write_bytes(make_portable_archive(
        snapshot_completed_stage(registry._stage(slot)), _BACKUP_PASSWORD,
    ))
    original = backup.read_bytes()
    target_id = uuid4()
    target = registry.root / SLOTS_DIRECTORY / target_id.hex
    with pytest.raises(DataStoreError):
        registry.review_restore_to_new_slot(backup, "wrong-password", target_id)
    plan = registry.review_restore_to_new_slot(backup, _BACKUP_PASSWORD, target_id)
    before = _bytes(registry.root)
    with pytest.raises(DataStoreError, match="Confirm"):
        registry.restore_to_new_slot(plan, _BACKUP_PASSWORD, confirmed=False)
    with pytest.raises(DataStoreError):
        registry.restore_to_new_slot(plan, "wrong-password", confirmed=True)
    monkeypatch.setattr(protected_state_store, "_LOCK_SECONDS", 0.05)
    with ProtectedProfileSelection(registry.root, protector).open_selected_session():
        with pytest.raises(DataStoreError, match="locked"):
            registry.restore_to_new_slot(plan, _BACKUP_PASSWORD, confirmed=True)
    backup.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    with pytest.raises(DataStoreError, match="changed"):
        registry.restore_to_new_slot(plan, _BACKUP_PASSWORD, confirmed=True)
    assert not target.exists() and _bytes(registry.root) == before
    backup.write_bytes(original)
    target.mkdir()
    (target / "competing.txt").write_bytes(b"synthetic competing stage")
    with pytest.raises(DataStoreError, match="exists"):
        registry.restore_to_new_slot(plan, _BACKUP_PASSWORD, confirmed=True)
    assert (target / "competing.txt").read_bytes() == b"synthetic competing stage"
    assert backup.read_bytes() == original


def test_reviewed_restore_refuses_unready_archive_without_staging(tmp_path: Path) -> None:
    registry, slot, _ = _registry(tmp_path / "registry")
    contents = snapshot_completed_stage(registry._stage(slot))
    history = json.loads(contents["patient_history.json"])
    history["records"]["voice"] = [{"audio_saved_path": "synthetic-legacy-reference"}]
    contents["patient_history.json"] = json.dumps(history).encode()
    contents["audio/invalid.wav"] = b"synthetic non-WAV"
    backup = tmp_path / "unready.ttbackup"
    backup.write_bytes(make_portable_archive(contents, _BACKUP_PASSWORD))
    target = uuid4()
    before = _bytes(registry.root)
    plan = registry.review_restore_to_new_slot(backup, _BACKUP_PASSWORD, target)
    assert not plan.ready and plan.unresolved_references == plan.invalid_recordings == 1
    with pytest.raises(DataStoreError, match="Resolve"):
        registry.restore_to_new_slot(plan, _BACKUP_PASSWORD, confirmed=True)
    assert _bytes(registry.root) == before


def test_reviewed_restore_binds_registry_and_current_revision(tmp_path: Path) -> None:
    registry, slot, protector = _registry(tmp_path / "registry")
    backup = tmp_path / "synthetic.ttbackup"
    backup.write_bytes(make_portable_archive(
        snapshot_completed_stage(registry._stage(slot)), _BACKUP_PASSWORD,
    ))
    target = uuid4()
    plan = registry.review_restore_to_new_slot(backup, _BACKUP_PASSWORD, target)
    copied = tmp_path / "separate-registry"
    shutil.copytree(registry.root, copied)
    other = ProtectedProfileSelection(copied, protector)
    before = _bytes(copied)
    with pytest.raises(DataStoreError, match="registry differs"):
        other.restore_to_new_slot(plan, _BACKUP_PASSWORD, confirmed=True)
    assert _bytes(copied) == before
    with registry.open_selected_session() as repository:
        state = repository.load()
        state["profile"]["first_name"] = "synthetic-newer"
        repository.save(state)
    with pytest.raises(DataStoreError, match="stale"):
        registry.restore_to_new_slot(plan, _BACKUP_PASSWORD, confirmed=True)
    plan = registry.review_restore_to_new_slot(backup, _BACKUP_PASSWORD, target)
    alternative = uuid4()
    stage_fresh_profile(registry.root / SLOTS_DIRECTORY / alternative.hex, protector)
    registry.reselect(registry.review_reselection(alternative), confirmed=True)
    with pytest.raises(DataStoreError, match="stale"):
        registry.restore_to_new_slot(plan, _BACKUP_PASSWORD, confirmed=True)
    assert not (registry.root / SLOTS_DIRECTORY / target.hex).exists()


def test_reviewed_restore_uncertain_stage_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, slot, _ = _registry(tmp_path / "registry")
    contents = snapshot_completed_stage(registry._stage(slot))
    backup = tmp_path / "synthetic.ttbackup"
    backup.write_bytes(make_portable_archive(contents, _BACKUP_PASSWORD))
    original = backup.read_bytes()
    target_id = uuid4()
    plan = registry.review_restore_to_new_slot(backup, _BACKUP_PASSWORD, target_id)
    before = _bytes(registry.root)
    stage = protected_profile_selection.stage_authenticated_snapshot

    def change_after_stage(
        snapshot: dict[str, bytes], destination: Path,
        key_protector: protected_state_store.ProfileKeyProtector,
    ) -> protected_state_store.ProtectedSnapshot:
        result = stage(snapshot, destination, key_protector)
        # Simulate another writer altering the external archive after staging.
        backup.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        return result

    monkeypatch.setattr(
        protected_profile_selection, "stage_authenticated_snapshot", change_after_stage,
    )
    with pytest.raises(DataStoreError, match="preserve the new stage"):
        registry.restore_to_new_slot(plan, _BACKUP_PASSWORD, confirmed=True)
    assert snapshot_completed_stage(registry._stage(target_id)) == contents
    assert backup.read_bytes() != original  # Preserve competing bytes, not an automatic rollback.
    after = _bytes(registry.root)
    assert {path: after[path] for path in before} == before
    with pytest.raises(DataStoreError, match="exists"):
        registry.restore_to_new_slot(plan, _BACKUP_PASSWORD, confirmed=True)
    with registry.open_selected_session() as repository:
        assert repository._profile_id == plan.current.profile_id


def test_restore_review_refuses_unsafe_source_or_missing_selector_history(tmp_path: Path) -> None:
    registry, slot, _ = _registry(tmp_path / "registry")
    backup = tmp_path / "synthetic.ttbackup"
    backup.write_bytes(make_portable_archive(
        snapshot_completed_stage(registry._stage(slot)), _BACKUP_PASSWORD,
    ))
    for path in (
        Path("relative.ttbackup"),
        tmp_path / "absent.ttbackup",
        registry.root / "inside.ttbackup",
    ):
        with pytest.raises(DataStoreError):
            registry.review_restore_to_new_slot(path, _BACKUP_PASSWORD, uuid4())
    with pytest.raises(DataStoreError, match="exists"):
        registry.review_restore_to_new_slot(backup, _BACKUP_PASSWORD, slot)
    lock = registry._selector().lock_path
    lock.unlink()
    before = _bytes(registry.root)
    with pytest.raises(DataStoreError):
        registry.review_restore_to_new_slot(backup, _BACKUP_PASSWORD, uuid4())
    assert not lock.exists() and _bytes(registry.root) == before


def _inactive_with_recording(
    registry: ProtectedProfileSelection, protector: _SyntheticProtector,
) -> UUID:
    target = uuid4()
    stage_fresh_profile(registry.root / SLOTS_DIRECTORY / target.hex, protector)
    repository = ProtectedApplicationRepository(registry._stage(target))
    audio = BytesIO()
    with wave.open(audio, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(8000)
        stream.writeframes(b"\x00\x00\x01\x00" * 250)
    state = repository.load()
    state["profile"]["first_name"] = "synthetic-inactive-deletion"
    repository.save(state)
    repository.append_recording(audio.getvalue())
    return target


def test_inactive_deletion_preserves_selection_and_other_slots_under_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, active, protector = _registry(tmp_path / "registry")
    target = _inactive_with_recording(registry, protector)
    other = uuid4()
    stage_fresh_profile(registry.root / SLOTS_DIRECTORY / other.hex, protector)
    # External synthetic backup/evidence is never part of the deletion.
    backup = tmp_path / "retained.ttbackup"
    backup.write_bytes(b"synthetic external evidence")
    store = registry._stage(target)
    target_path = store.path.parent
    before = _bytes(registry.root)
    plan = registry.review_inactive_deletion(target)
    assert plan.ready and plan.current.slot_id == active and plan.target.slot_id == target
    assert str(registry.root) not in repr(plan)
    assert _bytes(registry.root) == before
    marker = registry.root / RETIRED_DIRECTORY / (target.hex + ".retired")
    assert not marker.exists()
    remove = protected_profile_selection.remove_reviewed_payload
    seen: list[bool] = []
    monkeypatch.setattr(protected_state_store, "_LOCK_SECONDS", 0.05)

    def checked_remove(
        reviewed_store: protected_state_store.ProtectedStateStore,
        entries: tuple[DeletionEntry, ...],
    ) -> None:
        assert marker.is_file() and marker.stat().st_size == 0
        with pytest.raises(DataStoreError, match="locked"):
            with ProtectedProfileSelection(registry.root, protector).open_selected_session():
                pytest.fail("Deletion must hold the activity lease.")
        with pytest.raises(DataStoreError, match="locked"):
            store.load()
        seen.append(True)
        remove(reviewed_store, entries)

    monkeypatch.setattr(protected_profile_selection, "remove_reviewed_payload", checked_remove)
    assert registry.delete_inactive_slot(plan, confirmed=True) is None
    assert seen == [True] and not target_path.exists() and marker.read_bytes() == b""
    assert backup.read_bytes() == b"synthetic external evidence"
    remaining = _bytes(registry.root)
    relative_target = target_path.relative_to(registry.root)
    assert {
        path: value for path, value in before.items() if not path.is_relative_to(relative_target)
    } == {
        path: value for path, value in remaining.items()
        if not path.is_relative_to(Path(RETIRED_DIRECTORY))
    }
    with registry.open_selected_session() as repository:
        assert repository._profile_id == plan.current.profile_id
    assert registry.review_reselection(other).ready
    with pytest.raises(DataStoreError, match="retired"):
        registry.review_restore_to_new_slot(backup, _BACKUP_PASSWORD, target)
    # A direct closed-stage caller cannot make a retired slot selectable.
    stage_fresh_profile(target_path, protector)
    with pytest.raises(DataStoreError, match="retired"):
        registry.review_reselection(target)
    with pytest.raises(DataStoreError, match="retired"):
        registry.review_inactive_deletion(target)


def test_inactive_deletion_refuses_selected_cancel_busy_and_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, active, protector = _registry(tmp_path / "registry")
    target = _inactive_with_recording(registry, protector)
    before = _bytes(registry.root)
    with pytest.raises(DataStoreError, match="different inactive"):
        registry.review_inactive_deletion(active)
    plan = registry.review_inactive_deletion(target)
    with pytest.raises(DataStoreError, match="Confirm"):
        registry.delete_inactive_slot(plan, confirmed=False)
    monkeypatch.setattr(protected_state_store, "_LOCK_SECONDS", 0.05)
    with registry.open_selected_session():
        with pytest.raises(DataStoreError, match="locked"):
            registry.delete_inactive_slot(plan, confirmed=True)
    assert _bytes(registry.root) == before
    store = registry._stage(target)
    old = store.load()
    store.save(old.state, expected_revision=old.revision)
    with pytest.raises(DataStoreError, match="stale"):
        registry.delete_inactive_slot(plan, confirmed=True)
    plan = registry.review_inactive_deletion(target)
    registry.reselect(registry.review_reselection(target), confirmed=True)
    with pytest.raises(DataStoreError, match="stale"):
        registry.delete_inactive_slot(plan, confirmed=True)
    assert store.path.is_file() and not (registry.root / RETIRED_DIRECTORY).exists()


@pytest.mark.parametrize("kind", ["unexpected", "hardlink", "symlink"])
def test_inactive_deletion_refuses_unreviewed_or_linked_entries(
    tmp_path: Path, kind: str,
) -> None:
    registry, _, protector = _registry(tmp_path / "registry")
    target = _inactive_with_recording(registry, protector)
    store = registry._stage(target)
    plan = registry.review_inactive_deletion(target)
    if kind == "unexpected":
        extra = store.path.parent / "unmanaged.txt"
        extra.write_bytes(b"synthetic unmanaged")
    elif kind == "hardlink":
        extra = tmp_path / "synthetic-linked-state"
        try:
            os.link(store.path, extra)
        except OSError:
            pytest.skip("Hard links unavailable in test filesystem.")
    else:
        extra = store.path.parent / "unmanaged-link"
        outside = tmp_path / "outside.txt"
        outside.write_bytes(b"synthetic outside")
        try:
            extra.symlink_to(outside)
        except OSError:
            pytest.skip("Symlinks unavailable in test filesystem.")
    with pytest.raises(DataStoreError):
        registry.review_inactive_deletion(target)
    with pytest.raises(DataStoreError):
        registry.delete_inactive_slot(plan, confirmed=True)
    assert store.path.is_file() and extra.exists()
    assert not (registry.root / RETIRED_DIRECTORY).exists()


def test_inactive_deletion_uncertain_removal_keeps_marker_and_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, _, protector = _registry(tmp_path / "registry")
    target = _inactive_with_recording(registry, protector)
    plan = registry.review_inactive_deletion(target)
    store = registry._stage(target)
    marker = registry.root / RETIRED_DIRECTORY / (target.hex + ".retired")
    audio = next(store.path.with_name(store.path.name + ".audio").iterdir())
    before = store.path.read_bytes()

    def fail_after_one(
        _store: protected_state_store.ProtectedStateStore, _entries: tuple[DeletionEntry, ...],
    ) -> None:
        assert marker.is_file()
        audio.unlink()  # Synthetic filesystem fault after one approved removal.
        raise OSError("synthetic removal failure")

    monkeypatch.setattr(protected_profile_selection, "remove_reviewed_payload", fail_after_one)
    with pytest.raises(DataStoreError, match="preserve retired-slot evidence"):
        registry.delete_inactive_slot(plan, confirmed=True)
    assert marker.read_bytes() == b"" and not audio.exists()
    assert store.path.read_bytes() == before and store.lock_path.is_file()
    with pytest.raises(DataStoreError, match="retired"):
        registry.delete_inactive_slot(plan, confirmed=True)
    with pytest.raises(DataStoreError, match="retired"):
        registry.review_reselection(target)
    with registry.open_selected_session() as repository:
        assert repository._profile_id == plan.current.profile_id


def test_retired_history_is_ambiguous_without_selector_and_unsafe_marker_blocks(
    tmp_path: Path,
) -> None:
    root = tmp_path / "registry"
    (root / SLOTS_DIRECTORY).mkdir(parents=True)
    directory = root / RETIRED_DIRECTORY
    directory.mkdir()
    marker = directory / (uuid4().hex + ".retired")
    marker.touch()
    registry = ProtectedProfileSelection(root, _SyntheticProtector())
    assert registry.inspect_selection() is SelectionCondition.HISTORY_AMBIGUOUS
    with pytest.raises(DataStoreError):
        registry.stage_fresh_initial(uuid4(), confirmed=True)
    marker.write_bytes(b"synthetic invalid marker")
    assert registry.inspect_selection() is SelectionCondition.UNAVAILABLE


def test_inactive_deletion_binds_registry_and_physical_entry_identity(tmp_path: Path) -> None:
    registry, _, protector = _registry(tmp_path / "registry")
    target = _inactive_with_recording(registry, protector)
    plan = registry.review_inactive_deletion(target)
    copy = tmp_path / "separate-registry"
    shutil.copytree(registry.root, copy)
    other = ProtectedProfileSelection(copy, protector)
    before = _bytes(copy)
    with pytest.raises(DataStoreError, match="registry differs"):
        other.delete_inactive_slot(plan, confirmed=True)
    assert _bytes(copy) == before
    store = registry._stage(target)
    original = store.path.read_bytes()
    replacement = store.path.parent / "synthetic-replacement"
    replacement.write_bytes(original)
    os.replace(replacement, store.path)
    with pytest.raises(DataStoreError, match="stale"):
        registry.delete_inactive_slot(plan, confirmed=True)
    assert store.path.read_bytes() == original
    assert not (registry.root / RETIRED_DIRECTORY).exists()


def test_inactive_deletion_failure_before_marker_preserves_every_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, _, protector = _registry(tmp_path / "registry")
    target = _inactive_with_recording(registry, protector)
    plan = registry.review_inactive_deletion(target)
    before = _bytes(registry.root)

    def failed_publish(_root: Path, _slot_id: UUID) -> Path:
        raise OSError("synthetic retirement publication failure")

    monkeypatch.setattr(registry, "_publish_retirement", failed_publish)
    with pytest.raises(DataStoreError, match="preserve retired-slot evidence"):
        registry.delete_inactive_slot(plan, confirmed=True)
    assert _bytes(registry.root) == before
    assert registry.review_inactive_deletion(target) == plan


def test_selected_deletion_does_not_choose_another_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, first, protector = _registry(tmp_path / "registry")
    target = _inactive_with_recording(registry, protector)
    registry.reselect(registry.review_reselection(target), confirmed=True)
    backup = tmp_path / "retained.ttbackup"
    backup.write_bytes(b"synthetic backup remains")
    selector = registry.root / SELECTION_FILE
    store = registry._stage(target)
    target_path = store.path.parent
    plan = registry.review_selected_deletion()
    assert plan.ready and plan.target.slot_id == target
    assert str(registry.root) not in repr(plan)
    before = _bytes(registry.root)
    marker = registry.root / RETIRED_DIRECTORY / (target.hex + ".retired")
    remove = protected_profile_selection.remove_reviewed_payload
    seen: list[bool] = []
    monkeypatch.setattr(protected_state_store, "_LOCK_SECONDS", 0.05)

    def checked_remove(
        reviewed_store: protected_state_store.ProtectedStateStore,
        entries: tuple[DeletionEntry, ...],
    ) -> None:
        assert marker.is_file() and marker.read_bytes() == b""
        with pytest.raises(DataStoreError, match="locked"):
            with ProtectedProfileSelection(registry.root, protector).open_selected_session():
                pytest.fail("Selected deletion must hold the activity lease.")
        with pytest.raises(DataStoreError, match="locked"):
            store.load()
        seen.append(True)
        remove(reviewed_store, entries)

    monkeypatch.setattr(protected_profile_selection, "remove_reviewed_payload", checked_remove)
    registry.delete_selected_slot(plan, confirmed=True)
    assert seen == [True] and not target_path.exists() and marker.read_bytes() == b""
    assert selector.read_bytes() == before[Path(SELECTION_FILE)]
    assert backup.read_bytes() == b"synthetic backup remains"
    retained = _bytes(registry.root)
    relative_target = target_path.relative_to(registry.root)
    assert {
        path: value for path, value in before.items() if not path.is_relative_to(relative_target)
    } == {
        path: value for path, value in retained.items()
        if not path.is_relative_to(Path(RETIRED_DIRECTORY))
    }
    assert registry.inspect_selection() is SelectionCondition.RETIRED_SELECTION_ABSENT
    startup = prepare_protected_startup(registry)
    assert startup.route is ProtectedStartupRoute.REVIEW_RETIRED_SELECTION
    assert startup.repository is None
    with pytest.raises(DataStoreError, match="retired"):
        with registry.open_selected_session():
            pytest.fail("A retired selected profile must not open another profile.")
    plan_after = registry.review_after_retirement(first)
    assert plan_after.ready
    with pytest.raises(DataStoreError, match="Confirm"):
        registry.select_after_retirement(plan_after, confirmed=False)
    assert _bytes(registry.root) == retained
    registry.select_after_retirement(plan_after, confirmed=True)
    with registry.open_selected_session() as repository:
        assert repository._profile_id == plan_after.target.profile_id
    assert marker.read_bytes() == b"" and not target_path.exists()
    assert backup.read_bytes() == b"synthetic backup remains"


def test_delete_last_selected_then_create_and_select_separately(tmp_path: Path) -> None:
    registry, old, _ = _registry(tmp_path / "registry")
    selector = registry.root / SELECTION_FILE
    prior = selector.read_bytes()
    plan = registry.review_selected_deletion()
    registry.delete_selected_slot(plan, confirmed=True)
    assert not list((registry.root / SLOTS_DIRECTORY).iterdir())
    former = registry.review_retired_selection()
    assert former.slot_id == old and former.profile_id == plan.target.profile_id
    assert selector.read_bytes() == prior
    new = uuid4()
    with pytest.raises(DataStoreError, match="Confirm"):
        registry.stage_fresh_after_retirement(former, new, confirmed=False)
    with pytest.raises(DataStoreError, match="retired"):
        registry.stage_fresh_after_retirement(former, old, confirmed=True)
    assert not list((registry.root / SLOTS_DIRECTORY).iterdir())
    stage = registry.stage_fresh_after_retirement(former, new, confirmed=True)
    assert stage.ready and stage.slot_id == new and stage.profile_id != former.profile_id
    assert selector.read_bytes() == prior
    startup = prepare_protected_startup(registry)
    assert startup.route is ProtectedStartupRoute.REVIEW_RETIRED_SELECTION
    review = registry.review_after_retirement(new)
    assert review.target == stage
    registry.select_after_retirement(review, confirmed=True)
    assert prepare_protected_startup(registry).route is ProtectedStartupRoute.READY
    with registry.open_selected_session() as repository:
        assert repository._profile_id == stage.profile_id
        assert repository.load()["profile"]["first_name"] == ""
    assert (registry.root / RETIRED_DIRECTORY / (old.hex + ".retired")).read_bytes() == b""


def test_selected_deletion_cancel_busy_stale_and_copied_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, first, protector = _registry(tmp_path / "registry")
    other = _inactive_with_recording(registry, protector)
    plan = registry.review_selected_deletion()
    before = _bytes(registry.root)
    with pytest.raises(DataStoreError, match="Confirm"):
        registry.delete_selected_slot(plan, confirmed=False)
    monkeypatch.setattr(protected_state_store, "_LOCK_SECONDS", 0.05)
    with registry.open_selected_session():
        with pytest.raises(DataStoreError, match="locked"):
            registry.delete_selected_slot(plan, confirmed=True)
    assert _bytes(registry.root) == before
    copy = tmp_path / "copied-registry"
    shutil.copytree(registry.root, copy)
    copied = ProtectedProfileSelection(copy, protector)
    with pytest.raises(DataStoreError, match="registry differs"):
        copied.delete_selected_slot(plan, confirmed=True)
    assert _bytes(copy) == before
    store = registry._stage(first)
    original = store.path.read_bytes()
    replacement = store.path.parent / "replacement"
    replacement.write_bytes(original)
    os.replace(replacement, store.path)
    with pytest.raises(DataStoreError, match="stale"):
        registry.delete_selected_slot(plan, confirmed=True)
    assert store.path.read_bytes() == original
    plan = registry.review_selected_deletion()
    registry.reselect(registry.review_reselection(other), confirmed=True)
    with pytest.raises(DataStoreError, match="stale"):
        registry.delete_selected_slot(plan, confirmed=True)
    assert not (registry.root / RETIRED_DIRECTORY).exists()
    assert store.path.read_bytes() == original


def test_selected_retirement_partial_failure_blocks_startover_or_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, first, protector = _registry(tmp_path / "registry")
    target = _inactive_with_recording(registry, protector)
    registry.reselect(registry.review_reselection(target), confirmed=True)
    plan = registry.review_selected_deletion()
    store = registry._stage(target)
    selector = registry.root / SELECTION_FILE
    prior = selector.read_bytes()
    marker = registry.root / RETIRED_DIRECTORY / (target.hex + ".retired")
    audio = next(store.path.with_name(store.path.name + ".audio").iterdir())

    def fail_after_one(
        _store: protected_state_store.ProtectedStateStore, _entries: tuple[DeletionEntry, ...],
    ) -> None:
        assert marker.is_file()
        audio.unlink()
        raise OSError("synthetic removal failure")

    monkeypatch.setattr(protected_profile_selection, "remove_reviewed_payload", fail_after_one)
    with pytest.raises(DataStoreError, match="preserve retired-slot evidence"):
        registry.delete_selected_slot(plan, confirmed=True)
    assert marker.read_bytes() == b"" and not audio.exists()
    assert store.path.exists() and store.lock_path.exists() and selector.read_bytes() == prior
    assert registry.inspect_selection() is SelectionCondition.RETIRED_SELECTION_REMAINS
    assert prepare_protected_startup(registry).route is ProtectedStartupRoute.BLOCKED
    with pytest.raises(DataStoreError, match="uncertain"):
        registry.review_retired_selection()
    with pytest.raises(DataStoreError, match="uncertain"):
        registry.review_after_retirement(first)
    with pytest.raises(DataStoreError, match="retired"):
        registry.review_reselection(first)
    with pytest.raises(DataStoreError, match="retired"):
        registry.delete_selected_slot(plan, confirmed=True)
    assert marker.is_file() and registry._stage(first).path.exists()


def test_after_retirement_rejects_stale_target_marker_and_recreated_old_slot(
    tmp_path: Path,
) -> None:
    registry, old, protector = _registry(tmp_path / "registry")
    other = _inactive_with_recording(registry, protector)
    registry.delete_selected_slot(registry.review_selected_deletion(), confirmed=True)
    plan = registry.review_after_retirement(other)
    store = registry._stage(other)
    snapshot = store.load()
    store.save(snapshot.state, expected_revision=snapshot.revision)
    with pytest.raises(DataStoreError, match="stale"):
        registry.select_after_retirement(plan, confirmed=True)
    plan = registry.review_after_retirement(other)
    marker = registry.root / RETIRED_DIRECTORY / (old.hex + ".retired")
    replacement = marker.with_suffix(".temporary")
    replacement.touch()
    os.replace(replacement, marker)
    with pytest.raises(DataStoreError, match="history changed"):
        registry.select_after_retirement(plan, confirmed=True)
    plan = registry.review_after_retirement(other)
    stage_fresh_profile(registry.root / SLOTS_DIRECTORY / old.hex, protector)
    assert registry.inspect_selection() is SelectionCondition.RETIRED_SELECTION_REMAINS
    with pytest.raises(DataStoreError, match="uncertain"):
        registry.select_after_retirement(plan, confirmed=True)
    with pytest.raises(DataStoreError, match="retired"):
        registry._stage(old)


def test_selected_deletion_before_marker_fails_without_removing_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, _, _ = _registry(tmp_path / "registry")
    plan = registry.review_selected_deletion()
    before = _bytes(registry.root)

    def fail(_root: Path, _slot_id: UUID) -> Path:
        raise OSError("synthetic marker failure")

    monkeypatch.setattr(registry, "_publish_retirement", fail)
    with pytest.raises(DataStoreError, match="preserve retired-slot evidence"):
        registry.delete_selected_slot(plan, confirmed=True)
    assert _bytes(registry.root) == before
    assert registry.review_selected_deletion() == plan


def test_selected_deletion_refuses_extra_entries(tmp_path: Path) -> None:
    registry, active, _ = _registry(tmp_path / "registry")
    path = registry._stage(active).path.parent / "unreviewed"
    path.write_bytes(b"synthetic unrelated file")
    before = _bytes(registry.root)
    with pytest.raises(DataStoreError, match="Unexpected"):
        registry.review_selected_deletion()
    assert _bytes(registry.root) == before
    assert not (registry.root / RETIRED_DIRECTORY).exists()
