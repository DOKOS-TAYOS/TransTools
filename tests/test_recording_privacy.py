"""Verify the recording retention choices without physical audio or a Tk window."""

from datetime import date
from tkinter import Toplevel
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import numpy as np
import pytest

from audio import analyzer
from core.service import AppService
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


@pytest.mark.parametrize(
    ("help_mode", "privacy_key"),
    [
        ("standard", "recording.privacy_hint"),
        ("protected", "recording.privacy_hint.protected"),
        ("store", "recording.privacy_hint.store"),
    ],
)
def test_recording_confirmation_discloses_mode_privacy_limits(
    help_mode: str, privacy_key: str
) -> None:
    parent = MagicMock(spec=Toplevel)
    with (
        patch.object(recording_dialog, "t", side_effect=lambda key, **_kwargs: key),
        patch.object(recording_dialog.messagebox, "askyesno", return_value=False) as confirm,
    ):
        assert not recording_dialog._confirm_recording(
            parent, save_history=True, save_audio=False, help_mode=help_mode
        )
        assert confirm.call_args.args[1] == f"recording.confirm_body\n\n{privacy_key}"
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


def test_recording_uses_store_policy_without_legacy_mood_estimator() -> None:
    service = Mock(spec=AppService)
    service.automatic_mood_enabled = False
    service.uses_protected_storage = True
    audio = Mock()
    target_date = date(2026, 12, 17)
    with (
        patch.object(recording_dialog, "analyze_audio") as analyze,
        patch.object(recording_dialog, "_encode_wav", return_value=b"synthetic") as encode,
    ):
        recording_dialog._process_recorded_audio(
            service,
            audio,
            44100,
            target_date,
            save_history=True,
            save_audio=True,
        )
        analyze.assert_called_once_with(audio, 44100, estimate_mood=False)
        encode.assert_called_once_with(audio, 44100)
        service.add_protected_recording.assert_called_once_with(
            target_date=target_date,
            audio_wav=b"synthetic",
            analysis=analyze.return_value,
        )


def test_analysis_disables_only_emotion_heuristic(monkeypatch: pytest.MonkeyPatch) -> None:
    # Mock the native/library DSP, not the application analyzer or mood heuristic.
    backend = SimpleNamespace(
        note_to_hz=lambda note: 65.0 if note == "C2" else 2093.0,
        pyin=lambda *_args, **_kwargs: (np.array([180.0, np.nan, 220.0]), None, None),
        feature=SimpleNamespace(rms=lambda **_kwargs: np.array([[0.1, 0.2]])),
    )
    monkeypatch.setattr(analyzer, "librosa", backend)
    signal = np.zeros(22050)
    with patch.object(
        analyzer, "_estimate_mood_heuristic", wraps=analyzer._estimate_mood_heuristic
    ) as estimate:
        store = analyzer.analyze_audio(signal, 22050, estimate_mood=False)
        assert store.mood is None
        estimate.assert_not_called()
        standalone = analyzer.analyze_audio(signal, 22050)
        estimate.assert_called_once()
    assert standalone.mood is not None
    assert sum(standalone.mood) == pytest.approx(1.0)
    assert store.pitch_mean_hz == standalone.pitch_mean_hz == 200.0
    assert store.pitch_std_hz == standalone.pitch_std_hz == 20.0
    assert store.pitch_min_hz == standalone.pitch_min_hz == 180.0
    assert store.pitch_max_hz == standalone.pitch_max_hz == 220.0
    assert store.energy_rms == standalone.energy_rms == pytest.approx(0.15)
