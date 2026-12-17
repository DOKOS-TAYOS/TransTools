"""Recording dialog - record, analyze and register voice."""

from __future__ import annotations

import time
from datetime import date, datetime
from io import BytesIO
from threading import Thread
from tkinter import BooleanVar, StringVar, Toplevel, messagebox, ttk
from typing import Any

from audio import analyze_audio, record_audio
from config import UI_STYLE, get_audio_dir
from config.env import get_env_from_schema
from config.theme import prepare_ttk_window
from core.context import get_app_service
from core.legacy_profile_migration import AUDIO_REFERENCE_PREFIX
from core.service import AppService
from core.types import VoiceAnalysisResult
from frontend.window_utils import expand_window_size_to_requested_layout, place_window_centered
from i18n import t
from utils import AnalysisError, DataStoreError, RecordingError, get_logger

RECORDING_SYMBOL = "\u25cf"  # ● (black circle, typical recording indicator)

logger = get_logger(__name__)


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


def _confirm_recording(parent: Toplevel, *, save_history: bool, save_audio: bool) -> bool:
    """Ask before activating the microphone with the selected retention choices."""
    if not (save_history or save_audio):
        return False
    return messagebox.askyesno(
        t("recording.confirm_title"),
        t(
            "recording.confirm_body",
            history=t("recording.choice_yes" if save_history else "recording.choice_no"),
            audio=t("recording.choice_yes" if save_audio else "recording.choice_no"),
        ),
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
    result: VoiceAnalysisResult | None = analyze_audio(audio, sample_rate) if save_history else None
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
    save_audio_default = bool(get_env_from_schema("SAVE_AUDIO"))
    save_audio_var = BooleanVar(value=save_audio_default)
    save_history_var = BooleanVar(value=False)
    current_day_iso = date.today().isoformat()

    main_frame = ttk.Frame(dlg, padding=UI_STYLE["padding"])

    # --- Ready view: options + record button ---
    ready_frame = ttk.Frame(main_frame)
    status_var = StringVar(value=t("recording.ready"))
    ttk.Label(ready_frame, textvariable=status_var, wraplength=560).grid(
        column=0, row=0, columnspan=2, pady=4
    )

    ttk.Checkbutton(
        ready_frame,
        text=t("recording.save_history_now"),
        variable=save_history_var,
    ).grid(column=0, row=1, columnspan=2, sticky="w", pady=4)
    ttk.Checkbutton(
        ready_frame,
        text=t("recording.save_audio_now"),
        variable=save_audio_var,
    ).grid(column=0, row=2, columnspan=2, sticky="w", pady=4)

    ttk.Label(
        ready_frame,
        text=t("recording.for_today", date=current_day_iso),
        wraplength=560,
        justify="left",
    ).grid(column=0, row=3, columnspan=2, sticky="w", pady=(2, 0))
    ttk.Label(
        ready_frame,
        text=t("recording.self_mood_separate_hint"),
        wraplength=560,
        justify="left",
    ).grid(column=0, row=4, columnspan=2, sticky="w", pady=(2, 4))
    ttk.Label(
        ready_frame,
        text=t("recording.privacy_hint"),
        wraplength=560,
        justify="left",
    ).grid(column=0, row=5, columnspan=2, sticky="w", pady=(2, 4))

    record_btn = ttk.Button(
        ready_frame,
        text=t("recording.record"),
        width=UI_STYLE["button_width"],
    )
    record_btn.grid(column=0, row=6, padx=4, pady=8)
    close_btn = ttk.Button(
        ready_frame, text=t("menu.close"), command=dlg.destroy, width=UI_STYLE["button_width"]
    )
    close_btn.grid(column=1, row=6, padx=4, pady=8)

    # --- Recording view: only "Grabando" + symbol ---
    recording_frame = ttk.Frame(main_frame)
    recording_label = ttk.Label(
        recording_frame,
        text=f"{RECORDING_SYMBOL}  {t('recording.recording')}",
        font=(UI_STYLE["font_family"], 14),
    )
    recording_label.pack(pady=16, padx=16)

    recording_timer_active: dict[str, bool] = {"value": False}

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

    def _update_recording_timer(start_time: float, total_sec: int) -> None:
        if not recording_timer_active["value"] or not dlg.winfo_exists():
            return
        elapsed = int(time.time() - start_time)
        elapsed = min(elapsed, total_sec)
        txt = t("recording.progress", current=str(elapsed), total=str(total_sec))
        recording_label.configure(text=f"{RECORDING_SYMBOL}  {t('recording.recording')}  {txt}")
        if elapsed < total_sec and recording_timer_active["value"]:
            dlg.after(1000, _update_recording_timer, start_time, total_sec)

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

    def _set_busy(value: bool) -> None:
        is_busy["value"] = value
        btn_state = "disabled" if value else "normal"
        record_btn.configure(state=btn_state)
        close_btn.configure(state=btn_state)

    def _finish_record(kind: str, payload: Any, audio_path: str | None = None) -> None:
        if not dlg.winfo_exists():
            return
        _set_busy(False)

        if kind == "ok":
            _show_completed(audio_path=audio_path, history_saved=bool(payload))
            return

        recording_timer_active["value"] = False
        _show_ready()
        if kind == "recording":
            messagebox.showerror(t("recording.error_recording"), str(payload))
            status_var.set(t("recording.error_recording_msg"))
            return
        if kind == "analysis":
            messagebox.showerror(t("recording.error_analysis"), str(payload))
            status_var.set(t("recording.error_analysis_msg"))
            return
        if kind == "save":
            messagebox.showerror(t("recording.error_save"), str(payload))
            status_var.set(t("recording.error_save_msg"))
            return

        logger.exception("Unexpected error in record worker: %s", payload)
        messagebox.showerror(t("error.generic"), str(payload))
        status_var.set(t("recording.error_unexpected"))

    def _run_record_worker(
        target_date: date,
        should_save_audio: bool,
        should_save_history: bool,
    ) -> None:
        try:
            audio, sr = record_audio()
            if dlg.winfo_exists():

                def _to_analyzing() -> None:
                    recording_timer_active["value"] = False
                    _show_recording(
                        t("recording.analyzing" if should_save_history else "recording.saving")
                    )

                dlg.after(0, _to_analyzing)
            audio_path = _process_recorded_audio(
                app_service,
                audio,
                sr,
                target_date,
                save_history=should_save_history,
                save_audio=should_save_audio,
            )
            if dlg.winfo_exists():
                dlg.after(0, lambda p=audio_path: _finish_record("ok", should_save_history, p))
        except RecordingError as exc:
            if dlg.winfo_exists():
                dlg.after(0, lambda err=exc: _finish_record("recording", err))
        except AnalysisError as exc:
            if dlg.winfo_exists():
                dlg.after(0, lambda err=exc: _finish_record("analysis", err))
        except DataStoreError as exc:
            if dlg.winfo_exists():
                dlg.after(0, lambda err=exc: _finish_record("save", err))
        except Exception as exc:
            if dlg.winfo_exists():
                dlg.after(0, lambda err=exc: _finish_record("unexpected", err))

    def do_record() -> None:
        if is_busy["value"]:
            return
        target_date, should_save_audio = _collect_record_form_state(
            should_save_audio=bool(save_audio_var.get())
        )
        should_save_history = bool(save_history_var.get())
        if not (should_save_history or should_save_audio):
            status_var.set(t("recording.choose_retention"))
            return
        if not _confirm_recording(
            dlg, save_history=should_save_history, save_audio=should_save_audio
        ):
            return
        recording_timer_active["value"] = True
        total_sec = int(get_env_from_schema("RECORD_DURATION_SEC"))
        start_time = time.time()

        _show_recording(t("recording.recording"))
        status_var.set(t("recording.ready"))
        _set_busy(True)

        dlg.after(0, _update_recording_timer, start_time, total_sec)

        worker = Thread(
            target=_run_record_worker,
            args=(target_date, should_save_audio, should_save_history),
            daemon=True,
        )
        worker.start()

    record_btn.configure(command=do_record)

    _show_ready()
    main_frame.pack(fill="both")

    def _on_close() -> None:
        if is_busy["value"]:
            return
        dlg.destroy()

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
