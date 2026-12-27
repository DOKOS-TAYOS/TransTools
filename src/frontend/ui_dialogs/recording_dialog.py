"""Recording dialog - record, analyze and register voice."""

from __future__ import annotations

import time
import tkinter as tk
from collections.abc import Callable
from datetime import date, datetime
from io import BytesIO
from tkinter import BooleanVar, StringVar, Toplevel, messagebox, ttk

from audio import analyze_audio, record_audio
from config import UI_STYLE, get_audio_dir
from config.env import get_env_from_schema
from config.runtime_preferences import get_active_protected_preferences
from config.theme import prepare_ttk_window
from core.context import get_app_service
from core.legacy_profile_migration import AUDIO_REFERENCE_PREFIX
from core.service import AppService
from core.types import VoiceAnalysisResult
from frontend.recording_activity import (
    RecordingJob,
    RecordingOutcome,
    recording_activity_for,
)
from frontend.window_utils import expand_window_size_to_requested_layout, place_window_centered
from i18n import t
from utils import DataStoreError

RECORDING_SYMBOL = "\u25cf"  # ● (black circle, typical recording indicator)


def _bind_hover_help(widget: tk.Misc, parent: Toplevel, text: str) -> None:
    """Show a small explanatory popup while a help control is hovered or focused."""
    tooltip: Toplevel | None = None

    def show(_event: object | None = None) -> None:
        nonlocal tooltip
        if tooltip is not None and tooltip.winfo_exists():
            return
        tooltip = Toplevel(parent)
        tooltip.wm_overrideredirect(True)
        frame = ttk.Frame(tooltip, style="Card.TFrame", padding=8)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame,
            text=text,
            style="CardMuted.TLabel",
            justify="left",
            wraplength=360,
        ).pack(fill="both", expand=True)
        x = widget.winfo_rootx()
        y = widget.winfo_rooty() + widget.winfo_height() + 4
        tooltip.wm_geometry(f"+{x}+{y}")

    def hide(_event: object | None = None) -> None:
        nonlocal tooltip
        if tooltip is not None:
            try:
                tooltip.destroy()
            except tk.TclError:
                pass
            tooltip = None

    widget.bind("<Enter>", show, add="+")
    widget.bind("<Leave>", hide, add="+")
    widget.bind("<FocusIn>", show, add="+")
    widget.bind("<FocusOut>", hide, add="+")


def _save_audio(audio_data, sample_rate: int, enabled: bool) -> str:
    """Save audio to output/audio/ when requested.

    Args:
        audio_data: Float32 audio array.
        sample_rate: Sample rate in Hz.
        enabled: Whether this recording should be persisted.

    Returns:
        Path to saved file, or empty string if skipped.
    """
    if not enabled:
        return ""
    try:
        import soundfile as sf
    except ImportError:
        raise DataStoreError(t("recording.audio_writer_unavailable")) from None
    out_dir = get_audio_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = out_dir / f"recording_{ts}.wav"
    sf.write(str(path), audio_data, sample_rate)
    return str(path.resolve())


def _encode_wav(audio_data, sample_rate: int) -> bytes:
    """Encode the same PCM WAV into memory for the protected storage route."""
    try:
        import soundfile as sf
    except ImportError:
        raise DataStoreError(t("recording.audio_writer_unavailable")) from None
    stream = BytesIO()
    sf.write(stream, audio_data, sample_rate, format="WAV", subtype="PCM_16")
    return stream.getvalue()


def _collect_record_form_state(
    should_save_audio: bool,
    today: date | None = None,
) -> tuple[date, bool]:
    """Collect the recording form state from the visible controls."""
    return today or date.today(), should_save_audio


def _confirm_recording(
    parent: Toplevel, *, save_history: bool, save_audio: bool, help_mode: str = "standard"
) -> bool:
    """Ask before activating the microphone and show the applicable privacy limits."""
    if not (save_history or save_audio):
        return False
    privacy_key = {
        "standard": "recording.privacy_hint",
        "protected": "recording.privacy_hint.protected",
        "store": "recording.privacy_hint.store",
    }[help_mode]
    body = t(
        "recording.confirm_body",
        history=t("recording.choice_yes" if save_history else "recording.choice_no"),
        audio=t("recording.choice_yes" if save_audio else "recording.choice_no"),
    )
    return messagebox.askyesno(
        t("recording.confirm_title"),
        f"{body}\n\n{t(privacy_key)}",
        parent=parent,
        default="no",
    )


def _process_recorded_audio(
    app_service,
    audio,
    sample_rate: int,
    target_date: date,
    *,
    save_history: bool,
    save_audio: bool,
) -> str:
    """Analyze and persist only the information selected before recording."""
    if not (save_history or save_audio):
        return ""
    result: VoiceAnalysisResult | None = None
    if save_history:
        if isinstance(app_service, AppService) and not app_service.automatic_mood_enabled:
            result = analyze_audio(audio, sample_rate, estimate_mood=False)
        else:
            result = analyze_audio(audio, sample_rate)
    if save_audio and isinstance(app_service, AppService) and app_service.uses_protected_storage:
        return app_service.add_protected_recording(
            target_date=target_date,
            audio_wav=_encode_wav(audio, sample_rate),
            analysis=result,
        )
    audio_path = _save_audio(audio, sample_rate, enabled=True) if save_audio else ""
    if result is not None:
        app_service.add_voice_record(
            target_date=target_date,
            analysis=result,
            mood_self=None,
            audio_saved_path=audio_path or None,
        )
    return audio_path


def show_recording_dialog(parent, app_service=None) -> None:
    """Show recording dialog. Record -> Analyze -> Save.

    Args:
        parent: Parent Tk window. X closes and returns to main menu.
    """
    dlg = Toplevel(parent)
    prepare_ttk_window(dlg)
    dlg.title(t("menu.voice_record"))
    dlg.resizable(width=True, height=True)
    dlg.configure(background=UI_STYLE["bg"])

    app_service = app_service or get_app_service()
    activity = recording_activity_for(parent)
    save_audio_default = bool(get_env_from_schema("SAVE_AUDIO"))
    save_audio_var = BooleanVar(value=save_audio_default)
    save_history_var = BooleanVar(value=False)
    current_day_iso = date.today().isoformat()
    if not app_service.automatic_mood_enabled:
        help_mode = "store"
    elif get_active_protected_preferences() is not None:
        help_mode = "protected"
    else:
        help_mode = "standard"

    main_frame = ttk.Frame(dlg, padding=UI_STYLE["padding"])

    # --- Ready view: options + record button ---
    ready_frame = ttk.Frame(main_frame)
    status_var = StringVar(value=t("recording.ready"))
    ttk.Label(ready_frame, textvariable=status_var, wraplength=560).grid(
        column=0, row=0, columnspan=2, pady=4
    )
    ready_frame.columnconfigure(0, weight=1)

    history_option = ttk.Checkbutton(
        ready_frame,
        text=t("recording.save_history_now"),
        variable=save_history_var,
    )
    history_option.grid(column=0, row=1, sticky="w", pady=3)
    history_help = ttk.Button(ready_frame, text="?", width=2, style="Utility.TButton")
    history_help.grid(column=1, row=1, sticky="e", padx=(6, 0), pady=3)
    _bind_hover_help(
        history_help,
        dlg,
        t("recording.save_history_help." + help_mode),
    )

    audio_option = ttk.Checkbutton(
        ready_frame,
        text=t("recording.save_audio_now"),
        variable=save_audio_var,
    )
    audio_option.grid(column=0, row=2, sticky="w", pady=3)
    audio_help = ttk.Button(ready_frame, text="?", width=2, style="Utility.TButton")
    audio_help.grid(column=1, row=2, sticky="e", padx=(6, 0), pady=3)
    _bind_hover_help(
        audio_help,
        dlg,
        t("recording.save_audio_help." + help_mode),
    )

    ttk.Label(
        ready_frame,
        text=t("recording.for_today", date=current_day_iso),
        wraplength=560,
        justify="left",
    ).grid(column=0, row=3, columnspan=2, sticky="w", pady=(2, 0))
    ttk.Label(
        ready_frame,
        text=t("recording.privacy_compact"),
        wraplength=560,
        justify="left",
    ).grid(column=0, row=4, columnspan=2, sticky="w", pady=(2, 4))

    record_btn = ttk.Button(
        ready_frame,
        text=t("recording.record"),
        width=UI_STYLE["button_width"],
        state="disabled",
    )
    record_btn.grid(column=0, row=5, padx=4, pady=8)
    close_btn = ttk.Button(
        ready_frame, text=t("menu.close"), command=dlg.destroy, width=UI_STYLE["button_width"]
    )
    close_btn.grid(column=1, row=5, padx=4, pady=8)

    # --- Recording view: only "Grabando" + symbol ---
    recording_frame = ttk.Frame(main_frame)
    recording_label = ttk.Label(
        recording_frame,
        text=f"{RECORDING_SYMBOL}  {t('recording.recording')}",
        font=(UI_STYLE["font_family"], 14),
    )
    recording_label.pack(pady=16, padx=16)

    # --- Completed view: message + path (if saved) + exit button ---
    completed_frame = ttk.Frame(main_frame)
    completed_label = ttk.Label(
        completed_frame,
        text=t("recording.completed"),
        font=(UI_STYLE["font_family"], 14),
    )
    completed_label.pack(pady=(16, 8))
    path_label = ttk.Label(completed_frame, text="", wraplength=520)
    exit_btn = ttk.Button(
        completed_frame,
        text=t("menu.close"),
        command=dlg.destroy,
        width=UI_STYLE["button_width"],
    )

    pad = int(UI_STYLE["padding"])

    def _resize_to_frame(frame: ttk.Frame) -> None:
        def _do() -> None:
            dlg.update_idletasks()
            if not dlg.winfo_exists():
                return
            w = max(280, frame.winfo_reqwidth() + pad * 4)
            h = max(120, frame.winfo_reqheight() + pad * 2)
            w, h = expand_window_size_to_requested_layout(dlg, w, h)
            dlg.geometry(f"{w}x{h}")

        dlg.after_idle(_do)

    def _show_ready() -> None:
        recording_frame.pack_forget()
        completed_frame.pack_forget()
        ready_frame.pack(fill="both")
        _resize_to_frame(ready_frame)

    def _show_recording(msg: str) -> None:
        ready_frame.pack_forget()
        completed_frame.pack_forget()
        recording_label.configure(text=f"{RECORDING_SYMBOL}  {msg}")
        recording_frame.pack(fill="both")
        _resize_to_frame(recording_frame)

    def _show_completed(audio_path: str | None = None, *, history_saved: bool) -> None:
        completed_label.configure(
            text=t("recording.history_saved" if history_saved else "recording.history_not_saved")
        )
        ready_frame.pack_forget()
        recording_frame.pack_forget()
        if audio_path:
            if audio_path.startswith(AUDIO_REFERENCE_PREFIX):
                path_label.configure(text=t("recording.audio_saved_protected"))
            else:
                path_label.configure(text=t("recording.audio_saved_at", path=audio_path))
            path_label.pack(pady=(0, 12))
        else:
            path_label.pack_forget()
        exit_btn.pack(pady=8)
        completed_frame.pack(fill="both")
        _resize_to_frame(completed_frame)

    is_busy = {"value": False}

    def _update_record_button_state(*_args: object) -> None:
        enabled = bool(save_history_var.get() or save_audio_var.get()) and not is_busy["value"]
        record_btn.configure(state="normal" if enabled else "disabled")

    save_history_var.trace_add("write", _update_record_button_state)
    save_audio_var.trace_add("write", _update_record_button_state)
    _update_record_button_state()

    def _set_busy(value: bool) -> None:
        is_busy["value"] = value
        _update_record_button_state()
        close_btn.configure(state="disabled" if value else "normal")

    def _finish_record(outcome: RecordingOutcome, *, history_saved: bool) -> None:
        _set_busy(False)
        if outcome.kind == "ok":
            _show_completed(audio_path=outcome.audio_path, history_saved=history_saved)
            return
        _show_ready()
        errors = {
            "recording": ("recording.error_recording", "recording.error_recording_msg"),
            "analysis": ("recording.error_analysis", "recording.error_analysis_msg"),
            "save": ("recording.error_save", "recording.error_save_msg"),
            "unexpected": ("error.generic", "recording.error_unexpected"),
        }
        title, message = errors[outcome.kind]
        status_var.set(t(message))
        messagebox.showerror(t(title), t(message), parent=dlg)

    def _poll_job(
        job: RecordingJob,
        start_time: float,
        total_sec: int,
        history_saved: bool,
        processing_shown: bool = False,
    ) -> None:
        if not dlg.winfo_exists():
            return
        outcome = job.result_if_finished()
        if outcome is not None:
            activity.release(job)
            _finish_record(outcome, history_saved=history_saved)
            return

        if job.analyzing:
            if not processing_shown:
                _show_recording(t("recording.analyzing" if history_saved else "recording.saving"))
                processing_shown = True
        else:
            elapsed = min(int(time.monotonic() - start_time), total_sec)
            progress = t("recording.progress", current=str(elapsed), total=str(total_sec))
            recording_label.configure(
                text=f"{RECORDING_SYMBOL}  {t('recording.recording')}  {progress}"
            )
        dlg.after(100, _poll_job, job, start_time, total_sec, history_saved, processing_shown)

    def do_record() -> None:
        if is_busy["value"]:
            return
        if not activity.idle:
            status_var.set(t("recording.activity_busy"))
            return
        target_date, should_save_audio = _collect_record_form_state(
            should_save_audio=bool(save_audio_var.get())
        )
        should_save_history = bool(save_history_var.get())
        if not (should_save_history or should_save_audio):
            status_var.set(t("recording.choose_retention"))
            return
        if not _confirm_recording(
            dlg,
            save_history=should_save_history,
            save_audio=should_save_audio,
            help_mode=help_mode,
        ):
            return
        total_sec = int(get_env_from_schema("RECORD_DURATION_SEC"))

        def work(mark_analyzing: Callable[[], None]) -> str:
            # No Tk widget, variable, timer or callback access on this thread.
            audio, sr = record_audio(duration_sec=float(total_sec))
            mark_analyzing()
            return _process_recorded_audio(
                app_service,
                audio,
                sr,
                target_date,
                save_history=should_save_history,
                save_audio=should_save_audio,
            )

        try:
            job = activity.start(work)
        except RuntimeError:
            _finish_record(RecordingOutcome("unexpected"), history_saved=False)
            return
        if job is None:
            status_var.set(t("recording.activity_busy"))
            return

        start_time = time.monotonic()
        _show_recording(t("recording.recording"))
        status_var.set(t("recording.ready"))
        _set_busy(True)
        dlg.after(0, _poll_job, job, start_time, total_sec, should_save_history)

    record_btn.configure(command=do_record)

    _show_ready()
    main_frame.pack(fill="both")

    def _on_close() -> None:
        if is_busy["value"]:
            return
        dlg.destroy()

    close_btn.configure(command=_on_close)
    exit_btn.configure(command=_on_close)
    dlg.protocol("WM_DELETE_WINDOW", _on_close)
    dlg.transient(parent)
    dlg.update_idletasks()
    target_width = max(400, ready_frame.winfo_reqwidth() + (pad * 4))
    target_height = max(320, ready_frame.winfo_reqheight() + (pad * 2))
    target_width, target_height = expand_window_size_to_requested_layout(
        dlg,
        target_width,
        target_height,
    )
    dlg.minsize(target_width, target_height)
    place_window_centered(dlg, width=target_width, height=target_height)
