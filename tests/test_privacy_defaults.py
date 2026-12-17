"""Privacy-preserving configuration defaults."""

from pathlib import Path

import pytest
from dotenv import dotenv_values

from config.env import get_current_env_values, get_env_from_schema, write_env_file


def test_new_configuration_does_not_save_audio_or_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SAVE_AUDIO", raising=False)
    monkeypatch.delenv("LOG_FILE", raising=False)

    assert get_env_from_schema("SAVE_AUDIO") is False
    assert get_env_from_schema("LOG_FILE") == ""


def test_existing_explicit_settings_are_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAVE_AUDIO", "true")
    monkeypatch.setenv("LOG_FILE", "diagnostics.log")

    assert get_env_from_schema("SAVE_AUDIO") is True
    assert get_env_from_schema("LOG_FILE") == "diagnostics.log"


def test_empty_log_file_remains_disabled_after_configuration_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOG_FILE", "")
    assert get_env_from_schema("LOG_FILE") == ""

    env_path = tmp_path / ".env"
    write_env_file(env_path, get_current_env_values())
    assert dotenv_values(env_path)["LOG_FILE"] == ""
