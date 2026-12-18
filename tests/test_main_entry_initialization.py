"""Verify explicit startup initialization without opening the real application."""

from __future__ import annotations

import runpy
from pathlib import Path

import pytest


def test_main_defers_startup_until_called(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []

    def config() -> None:
        events.append("config")

    def language() -> None:
        events.append("language")

    def logging(**_kwargs: object) -> None:
        events.append("logging")

    def service() -> object:
        events.append("service")
        return object()

    def menu(**_kwargs: object) -> None:
        events.append("menu")

    monkeypatch.setattr("config.initialize_and_validate_config", config)
    monkeypatch.setattr("i18n.initialize_i18n", language)
    monkeypatch.setattr("utils.setup_logging", logging)
    monkeypatch.setattr("core.context.get_app_service", service)
    monkeypatch.setattr("frontend.start_main_menu", menu)
    monkeypatch.setenv("LOG_FILE", "")

    script = Path(__file__).resolve().parents[1] / "src" / "main.py"
    entry = runpy.run_path(str(script), run_name="transtools_entry_test")
    assert events == []

    entry["main"]()
    assert events == ["config", "language", "logging", "service", "menu"]
