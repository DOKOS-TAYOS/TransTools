"""Environment variable loading and .env schema for TransTools."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Type, Union

from config.constants import (
    LANGUAGE_ALIASES,
    SUPPORTED_LANGUAGE_CODES,
    VALID_LANGUAGE_INPUTS,
)
from config.runtime_preferences import (
    get_active_protected_preferences,
    require_legacy_configuration,
)
from utils import ConfigError

_EnvCastType = Type[Union[str, int, float, bool]]


def load_legacy_environment(env_path: Path | None = None) -> None:
    """Explicitly load legacy .env settings, preserving file-over-env priority."""
    require_legacy_configuration()
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    path = env_path if env_path is not None else Path(__file__).resolve().parents[2] / ".env"
    load_dotenv(dotenv_path=path, override=True)


def _validate_env_value(
    key: str,
    value: Any,
    schema_item: dict[str, Any],
) -> tuple[bool, Any]:
    """Validate env value against schema.

    Args:
        key: Environment variable name.
        value: Raw value to validate.
        schema_item: Schema entry with default, cast_type, options, etc.

    Returns:
        Tuple of (is_valid, corrected_value). If invalid, corrected_value is default.
    """
    default = schema_item["default"]
    cast_type = schema_item["cast_type"]

    if value is None:
        return False, default

    if key == "LANGUAGE" and cast_type is str:
        try:
            lang_lower = str(value).strip().lower()
            if lang_lower not in VALID_LANGUAGE_INPUTS:
                return False, default
            normalized = LANGUAGE_ALIASES.get(lang_lower, lang_lower)
            return True, normalized
        except (AttributeError, TypeError, ValueError):
            return False, default

    if key == "LOG_LEVEL" and cast_type is str:
        try:
            s = str(value).strip().upper()
            if s not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
                return False, default
            return True, s
        except (AttributeError, TypeError, ValueError):
            return False, default

    if "options" in schema_item:
        opts = schema_item["options"]
        try:
            if cast_type is str:
                if str(value).lower() not in [o.lower() for o in opts]:
                    return False, default
            elif value not in opts:
                return False, default
        except (AttributeError, TypeError, ValueError):
            return False, default

    if cast_type is int:
        try:
            iv = int(value)
            if key in ("UI_FONT_SIZE", "RECORD_DURATION_SEC"):
                if iv <= 0 or (key == "RECORD_DURATION_SEC" and iv > 300):
                    return False, default
        except (TypeError, ValueError, OverflowError):
            return False, default

    if cast_type is str:
        if key == "LOG_FILE":
            return True, str(value).strip()
        try:
            if not str(value).strip():
                return False, default
        except (AttributeError, TypeError):
            return False, default

    return True, value


ENV_SCHEMA: list[dict[str, Any]] = [
    {"key": "LANGUAGE", "default": "es", "cast_type": str, "options": SUPPORTED_LANGUAGE_CODES},
    {"key": "UI_THEME_MODE", "default": "dark", "cast_type": str, "options": ("dark", "light")},
    {"key": "UI_FONT_SIZE", "default": 16, "cast_type": int},
    {"key": "FILE_OUTPUT_DIR", "default": "output", "cast_type": str},
    {"key": "SAVE_AUDIO", "default": False, "cast_type": bool},
    {"key": "RECORD_DURATION_SEC", "default": 10, "cast_type": int},
    {
        "key": "LOG_LEVEL",
        "default": "INFO",
        "cast_type": str,
        "options": ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
    },
    {"key": "LOG_FILE", "default": "", "cast_type": str},
    {"key": "LOG_CONSOLE", "default": True, "cast_type": bool},
]

_ENV_SCHEMA_BY_KEY: dict[str, dict[str, Any]] = {i["key"]: i for i in ENV_SCHEMA}


def _format_env_value(raw_value: object) -> str:
    """Return a single-line .env value safe for one KEY=value assignment."""
    value = str(raw_value).replace("\r", " ").replace("\n", " ").strip()
    if " " in value or "#" in value:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def get_env(
    key: str,
    default: Any,
    cast_type: _EnvCastType = str,
) -> Union[str, int, float, bool]:
    """Get a validated legacy env variable or an exact protected preference.

    Args:
        key: Environment variable name.
        default: Default value if not set or invalid.
        cast_type: Type to cast value to (str, int, float, bool).

    Returns:
        Cast and validated value. Protected mode refuses unknown/non-preference
        keys and incompatible requested types rather than falling back.
    """
    preferences = get_active_protected_preferences()
    if preferences is not None:
        values: dict[str, str | int | bool] = {
            "LANGUAGE": preferences.language,
            "UI_THEME_MODE": preferences.theme_mode,
            "UI_FONT_SIZE": preferences.font_size,
            "SAVE_AUDIO": preferences.save_audio,
            "RECORD_DURATION_SEC": preferences.record_duration_sec,
        }
        selected = values.get(key)
        if selected is None or type(selected) is not cast_type:
            raise ConfigError("Configuration key is unavailable in protected mode.")
        return selected

    value = os.getenv(key)
    if value is None:
        return default

    schema_item = _ENV_SCHEMA_BY_KEY.get(key)
    if schema_item is None:
        try:
            if cast_type is bool:
                return value.lower() in ("true", "1", "yes")
            return cast_type(value)
        except (ValueError, TypeError):
            return default

    try:
        if cast_type is bool:
            casted_value = value.lower() in ("true", "1", "yes")
        else:
            casted_value = cast_type(value)
    except (ValueError, TypeError):
        return default

    _, corrected = _validate_env_value(key, casted_value, schema_item)
    return corrected


def get_env_from_schema(key: str) -> Any:
    """Get a legacy schema value or the matching protected runtime preference.

    Args:
        key: Environment variable name (must exist in ENV_SCHEMA).

    Returns:
        Value from env or schema default.

    Raises:
        KeyError: If key is not in ENV_SCHEMA.
        ConfigError: If the key is not allowed in protected mode.
    """
    item = _ENV_SCHEMA_BY_KEY.get(key)
    if item is None:
        raise KeyError(f"Unknown env key: {key}")
    return get_env(key, item["default"], item["cast_type"])


def get_current_env_values() -> dict[str, str]:
    """Current env values as strings for writing to .env.

    Returns:
        Dictionary of key -> string value for all schema keys.
    """
    require_legacy_configuration()
    result: dict[str, str] = {}
    for item in ENV_SCHEMA:
        key, default, cast_type = item["key"], item["default"], item["cast_type"]
        val = get_env(key, default, cast_type)
        if cast_type is bool:
            result[key] = "true" if val else "false"
        else:
            result[key] = str(val)
    return result


def write_env_file(env_path: Path, values: dict[str, str]) -> None:
    """Write .env file with key=value pairs.

    Args:
        env_path: Path to .env file.
        values: Dictionary of key -> value strings.
    """
    require_legacy_configuration()
    lines = [
        "# TransTools Configuration",
        "# Edit this file or use the configuration dialog.",
        "",
    ]
    for item in ENV_SCHEMA:
        key = item["key"]
        if key not in values:
            continue
        lines.append(f"{key}={_format_env_value(values[key])}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def initialize_and_validate_config() -> None:
    """Validate config at startup.

    Explicitly loads legacy .env then validates all schema keys. Invalid
    values fall back to defaults. Refresh the theme after loading the file.
    """
    load_legacy_environment()
    from config.theme import refresh_theme

    try:
        from utils import get_logger

        logger = get_logger(__name__)
    except ImportError:
        logger = None

    for item in ENV_SCHEMA:
        get_env(item["key"], item["default"], item["cast_type"])

    refresh_theme()
    if logger:
        logger.debug("Configuration validated")
