"""Synthetic tests for the explicit protected registry activity lease."""

from __future__ import annotations

import subprocess
import sys
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet, InvalidToken

from core import protected_state_store
from core.legacy_profile_migration import stage_fresh_profile
from core.protected_profile_selection import (
    ACTIVITY_LOCK,
    SELECTION_FILE,
    SLOTS_DIRECTORY,
    ProtectedProfileSelection,
    SelectionCondition,
)
from core.protected_repository import ProtectedApplicationRepository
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
