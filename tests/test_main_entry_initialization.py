"""Verify explicit startup initialization without opening the real application."""

from __future__ import annotations

import runpy
from collections.abc import Callable
from pathlib import Path
from typing import Any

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


def test_explicit_menu_uses_supplied_service_and_config_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = object()
    menu = object()
    callbacks = {
        "voice_study_callback": "_voice_study_callback",
        "medication_callback": "_medication_callback",
        "other_records_callback": "_other_records_callback",
        "habits_callback": "_habits_callback",
        "companion_callback": "_companion_callback",
        "contacts_callback": "_contacts_callback",
        "app_info_callback": "_app_info_callback",
        "view_data_callback": "_view_data_callback",
        "startup_callback": "_startup_callback",
    }
    seen: list[tuple[str, object, object]] = []
    configurations: list[object] = []

    def no_singleton() -> object:
        pytest.fail("Explicit menu must not resolve the global service")

    def config_action(window: object) -> None:
        configurations.append(window)

    def summary(supplied_service: object) -> str:
        assert supplied_service is service
        return "synthetic summary"

    def start_menu(**kwargs: Any) -> None:
        assert set(kwargs) == {*callbacks, "config_callback", "dashboard_summary_provider"}
        for name in callbacks:
            kwargs[name](menu)
        assert kwargs["dashboard_summary_provider"]() == "synthetic summary"
        kwargs["config_callback"](menu)

    def callback_for(name: str) -> Callable[[object, object], None]:
        def record(window: object, supplied_service: object) -> None:
            seen.append((name, window, supplied_service))

        return record

    monkeypatch.setattr("core.context.get_app_service", no_singleton)
    monkeypatch.setattr("frontend.start_main_menu", start_menu)
    script = Path(__file__).resolve().parents[1] / "src" / "main.py"
    entry = runpy.run_path(str(script), run_name="transtools_explicit_menu_test")
    run_menu = entry["_run_main_menu"]
    for name in callbacks.values():
        monkeypatch.setitem(run_menu.__globals__, name, callback_for(name))
    monkeypatch.setitem(run_menu.__globals__, "_dashboard_summary_text", summary)
    run_menu(service, config_callback=config_action)

    assert seen == [(name, menu, service) for name in callbacks.values()]
    assert configurations == [menu]
