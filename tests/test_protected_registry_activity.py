"""Synthetic tests for the explicit protected registry activity lease."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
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
from core import protected_startup, protected_state_store
from core.legacy_profile_migration import stage_fresh_profile
from core.protected_profile_selection import (
    ACTIVITY_LOCK,
    SELECTION_FILE,
    SLOTS_DIRECTORY,
    ProtectedProfileSelection,
    SelectionCondition,
)
from core.protected_repository import ProtectedApplicationRepository
from core.protected_startup import (
    ProtectedSessionOutcome,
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


class _UnformattableFailure(RuntimeError):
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
            raise _UnformattableFailure()
        try:
            with original_session() as repository:
                repositories.append(repository)
                yield repository
        finally:
            seen.append(("release", get_active_protected_preferences()))
        if failure == "release":
            raise _UnformattableFailure()

    @contextmanager
    def broken_scope(prefs: ProtectedPreferences) -> Iterator[None]:
        with protected_runtime_preferences(prefs):
            yield
        seen.append(("scope-exit", get_active_protected_preferences()))
        raise _UnformattableFailure()

    def construct(*_args: object, **_kwargs: object) -> AppService:
        seen.append(("construct", get_active_protected_preferences()))
        raise _UnformattableFailure()

    def run(service: AppService) -> None:
        seen.append(("callback", get_active_protected_preferences()))
        assert service.contacts_path == contacts
        assert service.needs_onboarding()
        if failure == "callback":
            raise _UnformattableFailure()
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
            raise _UnformattableFailure()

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
