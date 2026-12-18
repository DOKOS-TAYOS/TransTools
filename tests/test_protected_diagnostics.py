"""Synthetic diagnostics and UI error tests; no Tk display or real profile."""

from __future__ import annotations

import logging
import sys
import warnings
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from tkinter import Tk
from types import TracebackType
from typing import cast
from unittest.mock import MagicMock

import pytest

import config.theme as theme
from config.protected_preferences import ProtectedPreferences
from config.runtime_preferences import (
    get_active_protected_preferences,
    protected_runtime_preferences,
)
from frontend import error_reporting
from frontend.recording_activity import RecordingJob, RecordingOutcome
from i18n import t
from utils import DataStoreError


def test_scope_suppresses_existing_handlers_and_worker_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = logging.getLogger()
    before_disable = root.manager.disable
    logger = logging.getLogger("transtools.synthetic.protected")
    console = StringIO()
    stream_handler = logging.StreamHandler(console)
    stream_handler.addFilter(logging.Filter(logger.name))
    path = tmp_path / "synthetic.log"
    file_handler = logging.FileHandler(path, encoding="utf-8")
    monkeypatch.setattr(logger, "handlers", [file_handler])
    monkeypatch.setattr(logger, "propagate", True)
    monkeypatch.setattr(logger, "disabled", False)
    monkeypatch.setattr(logger, "level", logging.DEBUG)
    root.addHandler(stream_handler)
    handlers_before = tuple(root.handlers)

    def work(_mark: Callable[[], None]) -> str:
        try:
            raise DataStoreError("synthetic private worker error")
        except DataStoreError:
            logger.exception("synthetic private worker traceback")
            warnings.warn("synthetic private worker warning", stacklevel=1)
            raise

    try:
        logging.disable(logging.NOTSET)
        logger.info("before")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with protected_runtime_preferences(ProtectedPreferences()):
                assert root.manager.disable >= sys.maxsize
                assert tuple(root.handlers) == handlers_before
                assert logger.handlers == [file_handler]
                logger.critical("synthetic private root record")
                logger.log(100, "synthetic private custom severity")
                warnings.warn("synthetic private warning", stacklevel=1)
                job = RecordingJob(work)
                job.start()
                job.join()
                assert job.result_if_finished() == RecordingOutcome("save")
                assert not caught
            warnings.warn("after", stacklevel=1)
            assert [str(item.message) for item in caught] == ["after"]
        assert root.manager.disable == logging.NOTSET
        logger.info("after")
        file_handler.flush()
        assert path.read_text(encoding="utf-8").splitlines() == ["before", "after"]
        assert console.getvalue().splitlines() == ["before", "after"]
    finally:
        root.removeHandler(stream_handler)
        stream_handler.close()
        file_handler.close()
        logging.disable(before_disable)


def test_diagnostics_restore_after_callback_or_theme_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = logging.getLogger()
    previous_disable = root.manager.disable

    def fail_refresh() -> None:
        assert root.manager.disable >= sys.maxsize
        raise RuntimeError("synthetic theme failure")

    try:
        logging.disable(logging.WARNING)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            original_filters = list(warnings.filters)
            with pytest.raises(RuntimeError, match="synthetic callback"):
                with protected_runtime_preferences(ProtectedPreferences()):
                    warnings.warn("suppressed", stacklevel=1)
                    raise RuntimeError("synthetic callback")
            assert get_active_protected_preferences() is None
            assert root.manager.disable == logging.WARNING
            assert warnings.filters == original_filters
            monkeypatch.setattr(theme, "refresh_theme", fail_refresh)
            with pytest.raises(RuntimeError, match="synthetic theme failure"):
                with protected_runtime_preferences(ProtectedPreferences()):
                    pytest.fail("Theme failure must prevent scope entry.")
            assert get_active_protected_preferences() is None
            assert root.manager.disable == logging.WARNING
            assert warnings.filters == original_filters
            warnings.warn("restored", stacklevel=1)
            assert [str(item.message) for item in caught] == ["restored"]
    finally:
        logging.disable(previous_disable)


class _NoStringError(RuntimeError):
    def __str__(self) -> str:
        raise AssertionError("Protected errors must never be formatted.")


def _callback_error() -> tuple[type[BaseException], BaseException, TracebackType]:
    try:
        raise _NoStringError("synthetic private callback error")
    except _NoStringError as error:
        trace = error.__traceback__
        assert trace is not None
        return type(error), error, trace


@pytest.mark.parametrize("language", ["es", "en"])
def test_protected_operation_messages_do_not_format_exception(language: str) -> None:
    legacy_error = DataStoreError("synthetic legacy detail")
    assert error_reporting.operation_error_message(legacy_error, "save") == str(legacy_error)
    with protected_runtime_preferences(ProtectedPreferences(language=language)):
        error = _NoStringError("synthetic private error")
        save = error_reporting.operation_error_message(error, "save")
        export = error_reporting.operation_error_message(error, "export")
        assert save == t("error.protected.save") != "error.protected.save"
        assert export == t("error.protected.export") != "error.protected.export"
        assert save != export
    assert error_reporting.operation_error_message(legacy_error, "export") == str(legacy_error)


def test_protected_root_receives_only_bounded_callback_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_mock = MagicMock(spec=Tk)
    root = cast(Tk, root_mock)
    original = root.report_callback_exception
    show = MagicMock()
    monkeypatch.setattr(error_reporting.messagebox, "showerror", show)
    assert error_reporting.install_protected_callback_handler(root) is None
    assert root.report_callback_exception is original
    with protected_runtime_preferences(ProtectedPreferences(language="en")):
        failed = error_reporting.install_protected_callback_handler(root)
        assert failed is not None and not failed()
        assert root.report_callback_exception is not original
        root.report_callback_exception(*_callback_error())
        show.assert_called_once_with(t("error.generic"), t("error.protected.callback"), parent=root)
        assert not failed()
        root_mock.quit.assert_not_called()
        root_mock.destroy.assert_not_called()


def test_callback_reporter_is_not_reentrant_or_forcibly_destructive(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root_mock = MagicMock(spec=Tk)
    root = cast(Tk, root_mock)
    error = _callback_error()

    def reenter(*_args: object, **_kwargs: object) -> None:
        root.report_callback_exception(*error)

    show = MagicMock(side_effect=reenter)
    monkeypatch.setattr(error_reporting.messagebox, "showerror", show)
    with protected_runtime_preferences(ProtectedPreferences()):
        failed = error_reporting.install_protected_callback_handler(root)
        assert failed is not None and not failed()
        root.report_callback_exception(*error)
        show.assert_called_once()
        root_mock.quit.assert_not_called()
        show.side_effect = RuntimeError("synthetic report failure")
        root_mock.quit.side_effect = RuntimeError("synthetic quit failure")
        root.report_callback_exception(*error)
        root_mock.quit.assert_called_once()
        root_mock.destroy.assert_not_called()
        assert failed()
        root.report_callback_exception(*error)
        root_mock.quit.assert_called_once()
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""
