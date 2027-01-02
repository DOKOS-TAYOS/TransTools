"""Verify runtime isolation without starting Tk, real recording or profile I/O."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tkinter import Tk
from typing import cast
from unittest.mock import MagicMock

import pytest

import config.theme as theme
import core.context as context
import i18n
from config.env import (
    get_current_env_values,
    get_env,
    get_env_from_schema,
    initialize_and_validate_config,
    load_legacy_environment,
    write_env_file,
)
from config.paths import get_legacy_output_dir, get_output_dir, migrate_legacy_output_dir
from config.protected_preferences import ProtectedPreferences, ProtectedPreferencesStore
from config.runtime_preferences import (
    get_active_protected_preferences,
    protected_runtime_preferences,
)
from core.profile_transfer import (
    delete_user_profile,
    export_protected_profile,
    export_user_profile,
    import_protected_profile,
    import_user_profile,
)
from core.service import AppService
from frontend.date_widgets import get_calendar_locale
from frontend.ui_dialogs import config_dialog
from utils import ConfigError, setup_logging

_PROTECTED = ProtectedPreferences(
    language="en",
    theme_mode="light",
    font_size=21,
    save_audio=True,
    record_duration_sec=27,
)


def test_imports_do_not_load_legacy_dotenv_or_read_application_settings() -> None:
    """Use a fresh interpreter, not already imported pytest fixture modules."""
    root = Path(__file__).resolve().parents[1]
    script = """
import os
import sys
import dotenv

sys.path.insert(0, "src")
original_getenv = os.getenv
legacy_keys = {
    "LANGUAGE", "UI_THEME_MODE", "UI_FONT_SIZE", "FILE_OUTPUT_DIR",
    "SAVE_AUDIO", "RECORD_DURATION_SEC", "LOG_LEVEL", "LOG_FILE", "LOG_CONSOLE",
}

def no_dotenv(*args, **kwargs):
    raise AssertionError("Unexpected legacy .env read")

def guarded_getenv(key, default=None):
    if key in legacy_keys:
        raise AssertionError("Unexpected application environment lookup")
    return original_getenv(key, default)

dotenv.load_dotenv = no_dotenv
os.getenv = guarded_getenv
import config
from config.protected_preferences import ProtectedPreferences
from config.runtime_preferences import protected_runtime_preferences
before = dict(os.environ)
assert config.UI_STYLE["theme_mode"] == "dark"
with protected_runtime_preferences(ProtectedPreferences(theme_mode="light", language="en")):
    import i18n
    assert config.UI_STYLE["theme_mode"] == "light"
    assert i18n.t("config.save") == "Save"
assert config.UI_STYLE["theme_mode"] == "dark"
assert dict(os.environ) == before
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_legacy_dotenv_is_loaded_explicitly_with_existing_priority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("LANGUAGE=en\nUI_THEME_MODE=light\nUI_FONT_SIZE=23\n", encoding="utf-8")
    for key, value in (("LANGUAGE", "es"), ("UI_THEME_MODE", "dark"), ("UI_FONT_SIZE", "16")):
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    assert get_env_from_schema("LANGUAGE") == "es"
    load_legacy_environment(env_file)
    assert get_env_from_schema("LANGUAGE") == "en"
    assert get_env_from_schema("UI_FONT_SIZE") == 23
    assert get_env_from_schema("UI_THEME_MODE") == "light"


def test_legacy_initialization_refreshes_theme_after_loading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = theme.UI_STYLE.copy()

    def load() -> None:
        monkeypatch.setenv("UI_THEME_MODE", "light")
        monkeypatch.setenv("UI_FONT_SIZE", "22")

    monkeypatch.setattr("config.env.load_legacy_environment", load)
    try:
        initialize_and_validate_config()
        assert theme.UI_STYLE["theme_mode"] == "light"
        assert theme.UI_STYLE["font_size"] == 22
    finally:
        theme.UI_STYLE.clear()
        theme.UI_STYLE.update(original)


def test_scope_uses_only_snapshot_and_restores_legacy_style_language_and_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_style = theme.UI_STYLE.copy()
    style_identity = theme.UI_STYLE
    monkeypatch.setattr(i18n, "_current_lang", "es")
    monkeypatch.setenv("LANGUAGE", "es")
    monkeypatch.setenv("UI_THEME_MODE", "dark")
    monkeypatch.setenv("UI_FONT_SIZE", "16")
    monkeypatch.setenv("SAVE_AUDIO", "false")
    monkeypatch.setenv("RECORD_DURATION_SEC", "10")
    monkeypatch.setenv("FILE_OUTPUT_DIR", "synthetic-legacy")
    before_env = dict(os.environ)
    with protected_runtime_preferences(_PROTECTED):
        assert get_active_protected_preferences() is _PROTECTED
        assert get_env_from_schema("LANGUAGE") == "en"
        assert get_env_from_schema("UI_THEME_MODE") == "light"
        assert get_env_from_schema("UI_FONT_SIZE") == 21
        assert get_env_from_schema("SAVE_AUDIO") is True
        assert get_env_from_schema("RECORD_DURATION_SEC") == 27
        assert get_calendar_locale() == "en_US"
        assert i18n.t("config.save") == "Save"
        assert theme.UI_STYLE["theme_mode"] == "light"
        assert theme.UI_STYLE["font_size"] == 21
        with pytest.raises(ConfigError):
            get_env("UNKNOWN_SETTING", "synthetic")
        with pytest.raises(ConfigError):
            get_env("SAVE_AUDIO", "false", str)
        with pytest.raises(ConfigError):
            i18n.initialize_i18n()
        assert dict(os.environ) == before_env
    assert get_active_protected_preferences() is None
    assert theme.UI_STYLE is style_identity
    assert theme.UI_STYLE == original_style
    assert i18n.t("config.save") == "Guardar"
    assert get_calendar_locale() == "es_ES"
    assert get_env_from_schema("RECORD_DURATION_SEC") == 10
    assert dict(os.environ) == before_env


def test_legacy_operations_refused_before_any_io_or_ui(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_bytes(b"synthetic sentinel\n")
    target = tmp_path / "not-created"
    monkeypatch.setattr(context, "_SERVICE", cast(AppService, object()))
    parent = cast(Tk, MagicMock())
    create_window = MagicMock()
    monkeypatch.setattr(config_dialog, "Toplevel", create_window)
    operations: list[Callable[[], object]] = [
        lambda: load_legacy_environment(env_file),
        initialize_and_validate_config,
        get_current_env_values,
        lambda: write_env_file(env_file, {"LANGUAGE": "en"}),
        get_output_dir,
        get_legacy_output_dir,
        lambda: migrate_legacy_output_dir(tmp_path, target),
        lambda: get_env_from_schema("LOG_FILE"),
        lambda: get_env_from_schema("LOG_LEVEL"),
        lambda: get_env_from_schema("LOG_CONSOLE"),
        lambda: setup_logging(log_file=str(target / "test.log")),
        context.get_app_service,
        lambda: config_dialog.show_config_dialog(parent),
        lambda: config_dialog.run_profile_export_flow(None),
        lambda: config_dialog.run_profile_import_flow(None),
        lambda: config_dialog.run_profile_delete_flow(None),
        lambda: export_user_profile(target, tmp_path),
        lambda: import_user_profile(tmp_path, target),
        lambda: export_protected_profile(target, "synthetic password", tmp_path),
        lambda: import_protected_profile(env_file, "synthetic password", target),
        lambda: delete_user_profile(tmp_path, target),
    ]
    with protected_runtime_preferences(_PROTECTED):
        for operation in operations:
            with pytest.raises(ConfigError, match="protected mode"):
                operation()
    create_window.assert_not_called()
    assert env_file.read_bytes() == b"synthetic sentinel\n"
    assert not target.exists()
    assert list(tmp_path.iterdir()) == [env_file]


def test_worker_observes_same_scope_and_nested_or_concurrent_entry_is_refused() -> None:
    def worker() -> tuple[int, str]:
        with pytest.raises(ConfigError):
            get_output_dir()
        with pytest.raises(ConfigError, match="already active"):
            with protected_runtime_preferences(ProtectedPreferences()):
                pytest.fail("A concurrent scope must not be entered.")
        return int(get_env_from_schema("RECORD_DURATION_SEC")), i18n.t("config.save")

    with protected_runtime_preferences(_PROTECTED):
        with pytest.raises(ConfigError, match="already active"):
            with protected_runtime_preferences(ProtectedPreferences()):
                pytest.fail("A nested scope must not be entered.")
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(worker).result(timeout=5) == (27, "Save")
        assert get_active_protected_preferences() is _PROTECTED
    assert get_active_protected_preferences() is None


def test_saved_changes_apply_only_to_a_later_runtime_scope(tmp_path: Path) -> None:
    store = ProtectedPreferencesStore(tmp_path)
    baseline = store.load()
    with protected_runtime_preferences(baseline.preferences):
        saved = store.save(baseline, _PROTECTED)
        assert get_env_from_schema("RECORD_DURATION_SEC") == 5
        assert get_env_from_schema("SAVE_AUDIO") is False
    with protected_runtime_preferences(saved.preferences):
        assert get_env_from_schema("RECORD_DURATION_SEC") == 27
        assert get_env_from_schema("SAVE_AUDIO") is True


def test_exception_and_failed_theme_refresh_restore_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous_style = theme.UI_STYLE.copy()
    with pytest.raises(RuntimeError, match="synthetic callback"):
        with protected_runtime_preferences(_PROTECTED):
            raise RuntimeError("synthetic callback")
    assert get_active_protected_preferences() is None
    assert theme.UI_STYLE == previous_style

    def fail_refresh() -> None:
        theme.UI_STYLE["font_size"] = 101
        raise RuntimeError("synthetic refresh")

    monkeypatch.setattr(theme, "refresh_theme", fail_refresh)
    with pytest.raises(RuntimeError, match="synthetic refresh"):
        with protected_runtime_preferences(_PROTECTED):
            pytest.fail("A failed initialization must not enter the scope.")
    assert get_active_protected_preferences() is None
    assert theme.UI_STYLE == previous_style
