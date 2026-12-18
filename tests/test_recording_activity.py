"""Headless synthetic tests for the root recording lifecycle."""

from __future__ import annotations

from collections.abc import Callable
from threading import Event
from tkinter import TclError, Tk
from unittest.mock import MagicMock

import pytest

from frontend import ui_main_menu
from frontend.recording_activity import RecordingActivity, RecordingOutcome, recording_activity_for
from utils import AnalysisError, DataStoreError, RecordingError


def test_recording_progress_and_exclusion_until_worker_joined() -> None:
    activity = RecordingActivity()
    entered, finish = Event(), Event()

    def work(mark_analyzing: Callable[[], None]) -> str:
        mark_analyzing()
        entered.set()
        if not finish.wait(5):
            raise RuntimeError("synthetic test timed out")
        return "synthetic-reference"

    job = activity.start(work)
    assert job is not None
    try:
        assert entered.wait(5)
        assert job.analyzing and job.running
        assert job.result_if_finished() is None
        assert not activity.idle
        assert activity.start(work) is None
        with activity.exclusive_action() as allowed:
            assert not allowed
    finally:
        finish.set()
        job.join()
    assert job.result_if_finished() == RecordingOutcome("ok", "synthetic-reference")
    activity.release(job)
    with activity.exclusive_action() as allowed:
        assert allowed
        # A modal config dialog can enter a nested UI event loop.
        assert activity.start(work) is None
        with activity.exclusive_action() as nested:
            assert not nested
    assert activity.idle
    activity.shutdown()
    assert activity.start(work) is None


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (RecordingError, "recording"),
        (AnalysisError, "analysis"),
        (DataStoreError, "save"),
        (RuntimeError, "unexpected"),
        (SystemExit, "unexpected"),
    ],
)
def test_worker_results_are_bounded_on_error(error: type[BaseException], kind: str) -> None:
    activity = RecordingActivity()

    def work(_mark: Callable[[], None]) -> str:
        raise error("synthetic-private-exception-content")

    job = activity.start(work)
    assert job is not None
    job.join()
    result = job.result_if_finished()
    assert result is not None
    assert result.kind == kind
    assert result.audio_path == ""
    assert "synthetic-private-exception-content" not in repr(result)
    activity.shutdown()


def test_root_exit_and_config_gate_refuse_busy_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    root = MagicMock(spec=Tk)
    activity = recording_activity_for(root)
    assert recording_activity_for(root) is activity
    assert recording_activity_for(MagicMock(spec=Tk)) is not activity
    entered, finish = Event(), Event()
    warnings: list[object] = []
    config_calls: list[bool] = []

    def work(_mark: Callable[[], None]) -> str:
        entered.set()
        if not finish.wait(5):
            raise RuntimeError("synthetic test timed out")
        return ""

    monkeypatch.setattr(ui_main_menu, "_warn_recording_busy", warnings.append)
    job = activity.start(work)
    assert job is not None
    try:
        assert entered.wait(5)
        ui_main_menu.show_exit_confirmation(root)
        ui_main_menu._close_application(root)
        ui_main_menu._run_idle_action(root, lambda: config_calls.append(True))
        assert warnings == [root, root, root]
        root.destroy.assert_not_called()
        assert not config_calls
    finally:
        finish.set()
        job.join()
    ui_main_menu._run_idle_action(root, lambda: config_calls.append(True))
    assert config_calls == [True]
    ui_main_menu._close_application(root)
    root.destroy.assert_called_once_with()
    activity.shutdown()


def test_mainloop_error_joins_worker_before_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = MagicMock(spec=Tk)
    root.winfo_exists.return_value = True
    root.mainloop.side_effect = RuntimeError("synthetic mainloop failure")
    monkeypatch.setattr(ui_main_menu, "_MenuRoot", lambda: root)
    monkeypatch.setattr(ui_main_menu, "_populate_main_menu", lambda *_args, **_kwargs: None)
    entered, finish, completed = Event(), Event(), Event()

    def work(_mark: Callable[[], None]) -> str:
        entered.set()
        try:
            if not finish.wait(5):
                raise RuntimeError("synthetic test timed out")
            return ""
        finally:
            completed.set()

    def startup(_window: Tk) -> None:
        job = recording_activity_for(root).start(work)
        assert job is not None
        assert entered.wait(5)
        join = job.join

        def release_and_join() -> None:
            root.mainloop.assert_called_once_with()
            finish.set()
            join()

        monkeypatch.setattr(job, "join", release_and_join)

    def noop(_window: Tk) -> None:
        pass

    try:
        with pytest.raises(RuntimeError, match="synthetic mainloop failure"):
            ui_main_menu.start_main_menu(
                voice_study_callback=noop,
                medication_callback=noop,
                other_records_callback=noop,
                habits_callback=noop,
                companion_callback=noop,
                contacts_callback=noop,
                app_info_callback=noop,
                view_data_callback=noop,
                config_callback=noop,
                startup_callback=startup,
            )
        assert completed.is_set()
        root.destroy.assert_called_once_with()
        assert not recording_activity_for(root).idle
    finally:
        finish.set()


@pytest.mark.parametrize(
    "failure", ["root", "activity", "reporter", "populate", "startup", "mainloop", "destroy"],
)
def test_menu_owns_root_from_construction_until_cleanup(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    events: list[str] = []
    root = MagicMock(spec=Tk)
    activity = MagicMock(spec=RecordingActivity)

    def step(name: str) -> None:
        events.append(name)
        if failure == name:
            raise RuntimeError("synthetic " + name)

    def create_root() -> Tk:
        step("root")
        return root

    def get_activity(_root: Tk) -> RecordingActivity:
        step("activity")
        return activity

    def reporter(_root: Tk) -> None:
        step("reporter")

    def noop(_root: Tk) -> None:
        pass

    monkeypatch.setattr(ui_main_menu, "_MenuRoot", create_root)
    monkeypatch.setattr(ui_main_menu, "recording_activity_for", get_activity)
    monkeypatch.setattr(ui_main_menu, "install_protected_callback_handler", reporter)
    monkeypatch.setattr(
        ui_main_menu, "_populate_main_menu", lambda *_args, **_kwargs: step("populate"),
    )
    root.mainloop.side_effect = lambda: step("mainloop")
    root.destroy.side_effect = lambda: step("destroy")
    activity.shutdown.side_effect = lambda: step("shutdown")

    with pytest.raises(RuntimeError, match="synthetic " + failure):
        ui_main_menu.start_main_menu(
            voice_study_callback=noop, medication_callback=noop,
            other_records_callback=noop, habits_callback=noop, companion_callback=noop,
            contacts_callback=noop, app_info_callback=noop, view_data_callback=noop,
            config_callback=noop, startup_callback=lambda _root: step("startup"),
        )
    normal = ["root", "activity", "reporter", "populate", "startup", "mainloop"]
    if failure == "destroy":
        assert events == [*normal, "shutdown", "destroy"]
    else:
        expected = normal[:normal.index(failure) + 1]
        if failure not in ("root", "activity"):
            expected.append("shutdown")
        if failure != "root":
            expected.append("destroy")
        assert events == expected


def test_menu_reports_failed_callback_reporter_after_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = MagicMock(spec=Tk)
    monkeypatch.setattr(ui_main_menu, "_MenuRoot", lambda: root)
    monkeypatch.setattr(ui_main_menu, "_populate_main_menu", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        ui_main_menu, "install_protected_callback_handler", lambda _root: lambda: True,
    )

    def noop(_root: Tk) -> None:
        pass

    with pytest.raises(RuntimeError, match="Protected callback reporting failed"):
        ui_main_menu.start_main_menu(
            voice_study_callback=noop, medication_callback=noop,
            other_records_callback=noop, habits_callback=noop, companion_callback=noop,
            contacts_callback=noop, app_info_callback=noop, view_data_callback=noop,
            config_callback=noop,
        )
    assert not recording_activity_for(root).idle
    root.destroy.assert_called_once_with()


def test_menu_root_only_marks_successful_destruction_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Tk, "__init__", lambda _self: None)
    destroy = MagicMock(side_effect=[TclError("synthetic teardown failure"), None])
    monkeypatch.setattr(Tk, "destroy", destroy)
    root = ui_main_menu._MenuRoot()
    with pytest.raises(TclError, match="synthetic teardown failure"):
        root.destroy()
    root.destroy()
    root.destroy()
    assert destroy.call_count == 2
