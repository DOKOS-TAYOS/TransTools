"""Explicit protected startup preparation, not the default application entry.

The caller supplies the dedicated registry and authorized key protector through
ProtectedProfileSelection. All other writers must be closed. This module never
starts a legacy service or creates a registry, selector, stage or recovery plan.
Preparation is a closed-writer observation. The separate explicit runner holds
an activity lease for a synchronous application callback; normal GUI startup
still does not call either path.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from config.protected_preferences import ProtectedPreferencesStore
from config.runtime_preferences import (
    get_active_protected_preferences,
    protected_runtime_preferences,
)
from core.protected_profile_selection import ProtectedProfileSelection, SelectionCondition
from core.protected_repository import ProtectedApplicationRepository
from core.protected_state_store import ProtectedSnapshot
from utils import DataStoreError

if TYPE_CHECKING:
    from core.service import AppService


class ProtectedStartupRoute(StrEnum):
    """Bounded next screen/decision, never automatic recovery or setup."""

    READY = "ready"
    REVIEW_NEW_SETUP = "review-new-setup"
    REVIEW_MISSING_SELECTION = "review-missing-selection"
    REVIEW_STRUCTURAL_DAMAGE = "review-structural-damage"
    REVIEW_RETIRED_SELECTION = "review-retired-selection"
    SELECTED_STAGE_UNAVAILABLE = "selected-stage-unavailable"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class ProtectedStartupResult:
    """Only READY carries the authenticated selected repository.

    The repository is deliberately omitted from repr. No paths, identifiers,
    data contents or underlying exception details are part of the status.
    """

    route: ProtectedStartupRoute
    condition: SelectionCondition
    repository: ProtectedApplicationRepository | None = field(default=None, repr=False)


_REVIEW_ROUTES = {
    SelectionCondition.EMPTY_WITHOUT_HISTORY_EVIDENCE: ProtectedStartupRoute.REVIEW_NEW_SETUP,
    SelectionCondition.MISSING_WITH_LOCK: ProtectedStartupRoute.REVIEW_MISSING_SELECTION,
    SelectionCondition.STRUCTURAL_DAMAGE: ProtectedStartupRoute.REVIEW_STRUCTURAL_DAMAGE,
    SelectionCondition.RETIRED_SELECTION_ABSENT: ProtectedStartupRoute.REVIEW_RETIRED_SELECTION,
}


def prepare_protected_startup(selection: ProtectedProfileSelection) -> ProtectedStartupResult:
    """Open only the exact authenticated selected stage, without legacy fallback.

    A marker-only observation is never readiness. The ordinary open_selected
    checks stage identity, complete inventory and readiness and rechecks the
    selector; expected data/access errors become a bounded blocked result.
    Setup and recovery require a separate reviewed, confirmed action. This
    does not create AppService or use the default singleton or configuration.
    """
    condition = selection.inspect_selection()
    if condition is not SelectionCondition.AUTHENTICATED_MARKER:
        return ProtectedStartupResult(
            _REVIEW_ROUTES.get(condition, ProtectedStartupRoute.BLOCKED), condition,
        )
    try:
        repository = selection.open_selected()
    except (DataStoreError, OSError):
        return ProtectedStartupResult(
            ProtectedStartupRoute.SELECTED_STAGE_UNAVAILABLE, condition,
        )
    return ProtectedStartupResult(ProtectedStartupRoute.READY, condition, repository)


def run_protected_app_session(
    selection: ProtectedProfileSelection,
    run: Callable[[AppService], None],
    *,
    contacts_path: Path,
    expected_selection: ProtectedSnapshot | None = None,
    automatic_mood_enabled: bool = True,
) -> None:
    """Construct an explicit service inside the authenticated activity lease.

    This is a synchronous integration boundary, not a GUI entry point or a
    setup/recovery procedure. The supplied callback must finish and join all
    workers and callbacks before returning or raising, and must not retain
    service, plaintext or cipher references. A failed selection never creates
    a service. Constructor and callback errors propagate without fallback or
    logging here; the repository context invalidates access and releases its
    lease even on error. Contacts are explicitly supplied, not inferred from
    the legacy configuration. No singleton is set or returned.
    """
    session = (
        selection.open_selected_session() if expected_selection is None
        else selection.open_selected_session(expected_selection=expected_selection)
    )
    with session as repository:
        from core.service import AppService

        service = AppService(
            repository=repository,
            contacts_path=contacts_path,
            automatic_mood_enabled=automatic_mood_enabled,
        )
        run(service)


class ProtectedSessionOutcome(StrEnum):
    """Top-level result only, without an exception, profile or service reference."""

    COMPLETED = "completed"
    FAILED = "failed"


def run_bounded_protected_app_session(
    selection: ProtectedProfileSelection,
    run: Callable[[AppService], None],
    *,
    contacts_path: Path,
    preferences_store: ProtectedPreferencesStore,
    expected_selection: ProtectedSnapshot | None = None,
    automatic_mood_enabled: bool = True,
) -> ProtectedSessionOutcome:
    """Inactive entry boundary for one explicitly selected protected lifetime.

    The exclusive process owner supplies a safe preferences directory, registry,
    contacts path and synchronous callback. Load one preference snapshot, then
    hold its runtime/diagnostic scope around the entire authenticated lease.
    No legacy fallback, new setup, recovery, save or UI creation is implied.
    On failure return only FAILED, even when scope entry/exit, selection,
    construction, callback, cleanup, SystemExit or KeyboardInterrupt fails.
    No exception formatting, logging or implicit Tk error window is attempted.

    The callback must close windows and join its workers before returning or
    raising. FAILED is a terminal result: do not retry, start another session
    or pump surviving UI callbacks in this process. It cannot certify successful
    cleanup, stop an interrupted/hung worker, intercept native/direct output,
    or protect failures before this function is entered. The eventual launcher
    must handle the bounded result without emitting private diagnostics.
    """
    try:
        if get_active_protected_preferences() is not None:
            return ProtectedSessionOutcome.FAILED
        snapshot = preferences_store.load()
        with protected_runtime_preferences(snapshot.preferences):
            run_protected_app_session(
                selection,
                run,
                contacts_path=contacts_path,
                expected_selection=expected_selection,
                automatic_mood_enabled=automatic_mood_enabled,
            )
    except BaseException:
        return ProtectedSessionOutcome.FAILED
    return ProtectedSessionOutcome.COMPLETED
