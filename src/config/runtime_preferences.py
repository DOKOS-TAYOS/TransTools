"""Inactive, process-scoped runtime preferences for a protected application.

The synchronous caller must own the complete application lifetime: no existing
legacy UI/service activity, and all workers and windows closed before exit.
This is a cooperative configuration boundary, not a filesystem sandbox.
Ordinary Python diagnostic output is suppressed for its active lifetime.
The default launcher does not enter it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock

from config.protected_preferences import ProtectedPreferences
from utils import ConfigError
from utils.logging_config import protected_diagnostic_scope

_scope_lock = Lock()
_active_preferences: ProtectedPreferences | None = None


def get_active_protected_preferences() -> ProtectedPreferences | None:
    """Return the immutable runtime snapshot, including on worker threads."""
    with _scope_lock:
        return _active_preferences


def require_legacy_configuration() -> None:
    """Refuse a legacy-only operation during the protected runtime scope."""
    if get_active_protected_preferences() is not None:
        raise ConfigError("Legacy configuration is unavailable in protected mode.")


@contextmanager
def protected_runtime_preferences(preferences: ProtectedPreferences) -> Iterator[None]:
    """Apply one explicit snapshot until normal or exceptional scope exit.

    Nested/concurrent scopes are refused. A process-wide scope is intentional:
    a worker must not revert to legacy settings merely because it is a new
    thread. The caller must join workers before exit; there is no revocation of
    previously retained values. This function never selects a profile, loads
    preferences from disk, changes the environment, or starts a session.
    """
    global _active_preferences
    if type(preferences) is not ProtectedPreferences:
        raise ConfigError("Invalid protected runtime preferences.")

    from config.theme import UI_STYLE, refresh_theme

    with _scope_lock:
        if _active_preferences is not None:
            raise ConfigError("Protected runtime preferences are already active.")
        previous_style = UI_STYLE.copy()
        _active_preferences = preferences
    try:
        with protected_diagnostic_scope():
            try:
                refresh_theme()
                yield
            finally:
                # Preserve the shared dict identity held by existing UI modules.
                UI_STYLE.clear()
                UI_STYLE.update(previous_style)
    finally:
        with _scope_lock:
            _active_preferences = None
