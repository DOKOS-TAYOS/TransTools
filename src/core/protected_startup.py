"""Explicit protected startup preparation, not the default application entry.

The caller supplies the dedicated registry and authorized key protector through
ProtectedProfileSelection. All other writers must be closed. This module never
starts a legacy service or creates a registry, selector, stage or recovery plan.
It does not hold a process-lifetime lease: integrate that lifecycle before
exposing this path to normal application startup.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from core.protected_profile_selection import ProtectedProfileSelection, SelectionCondition
from core.protected_repository import ProtectedApplicationRepository
from utils import DataStoreError


class ProtectedStartupRoute(StrEnum):
    """Bounded next screen/decision, never automatic recovery or setup."""

    READY = "ready"
    REVIEW_NEW_SETUP = "review-new-setup"
    REVIEW_MISSING_SELECTION = "review-missing-selection"
    REVIEW_STRUCTURAL_DAMAGE = "review-structural-damage"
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
