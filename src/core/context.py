"""Application service singleton context."""

from __future__ import annotations

from config.runtime_preferences import require_legacy_configuration

from .service import AppService

_SERVICE: AppService | None = None


def get_app_service() -> AppService:
    """Return process-wide AppService singleton."""
    require_legacy_configuration()
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = AppService()
    return _SERVICE
