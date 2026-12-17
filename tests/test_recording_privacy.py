"""Verify the recording retention choices without physical audio or a Tk window."""

from datetime import date
from tkinter import Toplevel
from unittest.mock import MagicMock, Mock, patch

import pytest

from frontend.ui_dialogs import recording_dialog
from frontend.ui_dialogs.onboarding_dialog import _build_summary_text


@pytest.mark.parametrize(
    ("save_history", "save_audio"),
    [(False, False), (False, True), (True, False), (True, True)],
)
def test_recording_retention(save_history: bool, save_audio: bool) -> None:
    service = Mock()
    audio = Mock()
    analysis = Mock()
    target_date = date(2026, 12, 17)
    with (
        patch.object(recording_dialog, "analyze_audio", return_value=analysis) as analyze,
        patch.object(recording_dialog, "_save_audio", return_value="example.wav") as save,
    ):
        result = recording_dialog._process_recorded_audio(
            service,
            audio,
            44100,
            target_date,
            save_history=save_history,
            save_audio=save_audio,
        )
    if save_audio:
        save.assert_called_once_with(audio, 44100, enabled=True)
        assert result == "example.wav"
    else:
        save.assert_not_called()
        assert result == ""
    if save_history:
        analyze.assert_called_once_with(audio, 44100)
        service.add_voice_record.assert_called_once_with(
            target_date=target_date,
            analysis=analysis,
            mood_self=None,
            audio_saved_path="example.wav" if save_audio else None,
        )
    else:
        analyze.assert_not_called()
        service.add_voice_record.assert_not_called()


def test_recording_confirmation_defaults_to_no_and_propagates_refusal() -> None:
    parent = MagicMock(spec=Toplevel)
    with patch.object(recording_dialog.messagebox, "askyesno", return_value=False) as confirm:
        assert not recording_dialog._confirm_recording(
            parent, save_history=True, save_audio=False
        )
        assert confirm.call_args.kwargs["default"] == "no"
        assert confirm.call_args.kwargs["parent"] is parent


def test_recording_confirmation_skips_dialog_without_retention() -> None:
    parent = MagicMock(spec=Toplevel)
    with patch.object(recording_dialog.messagebox, "askyesno") as confirm:
        assert not recording_dialog._confirm_recording(
            parent, save_history=False, save_audio=False
        )
        confirm.assert_not_called()


def test_onboarding_summary_does_not_display_disabled_dose() -> None:
    summary = _build_summary_text(
        first_name="Example",
        has_next_med=False,
        med_date="2026-12-17",
        period=7,
        dose="synthetic-hidden-dose",
        has_next_medical=False,
        med_visit="2026-12-17",
        has_next_psych=False,
        psych_visit="2026-12-17",
    )
    assert "synthetic-hidden-dose" not in summary
