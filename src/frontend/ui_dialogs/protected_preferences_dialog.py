"""Stand-alone protected-mode preferences; not wired into the default launcher."""

from __future__ import annotations

from tkinter import BooleanVar, StringVar, TclError, Tk, Toplevel, messagebox, ttk

from config import UI_STYLE
from config.protected_preferences import ProtectedPreferences, ProtectedPreferencesStore
from config.theme import prepare_ttk_window
from frontend.window_utils import place_window_centered
from i18n import t
from utils import DataStoreError


def build_protected_preferences(
    *, language: str, theme_mode: str, font_size: str, save_audio: bool, duration: str,
) -> ProtectedPreferences:
    """Reject invalid form values; do not silently clamp or persist other keys."""
    try:
        return ProtectedPreferences(
            language=language,
            theme_mode=theme_mode,
            font_size=int(font_size),
            save_audio=save_audio,
            record_duration_sec=int(duration),
        )
    except (TypeError, ValueError):
        raise DataStoreError("Invalid protected application preferences.") from None


def show_protected_preferences_dialog(
    parent: Tk | Toplevel, store: ProtectedPreferencesStore,
) -> bool:
    """Edit only an explicit preference snapshot, with no restart or profile actions.

    A future caller must use the recording/configuration gate, apply persisted
    preferences only to a later entry, and coordinate normal session closure.
    """
    try:
        snapshot = store.load()
    except DataStoreError:
        messagebox.showerror(t("error.generic"), t("config.protected.unavailable"), parent=parent)
        return False

    current = snapshot.preferences
    dlg = Toplevel(parent)
    prepare_ttk_window(dlg)
    dlg.title(t("menu.config"))
    dlg.transient(parent)
    dlg.resizable(False, False)
    body = ttk.Frame(dlg, padding=UI_STYLE["padding"] * 2)
    body.pack(fill="both", expand=True)
    language = StringVar(value=current.language)
    themes = {mode: t(f"config.ui.theme_mode_{mode}") for mode in ("dark", "light")}
    theme = StringVar(value=themes[current.theme_mode])
    font_size = StringVar(value=str(current.font_size))
    save_audio = BooleanVar(value=current.save_audio)
    duration = StringVar(value=str(current.record_duration_sec))

    def row(index: int, title: str, widget: ttk.Widget) -> None:
        ttk.Label(body, text=t(title)).grid(row=index, column=0, sticky="w", padx=8, pady=6)
        widget.grid(row=index, column=1, sticky="w", padx=8, pady=6)

    row(0, "config.general.language", ttk.Combobox(
        body, textvariable=language, values=("es", "en"), state="readonly", width=10,
    ))
    row(1, "config.ui.theme_mode", ttk.Combobox(
        body, textvariable=theme, values=tuple(themes.values()), state="readonly", width=18,
    ))
    row(2, "config.ui.font_size", ttk.Spinbox(
        body, from_=8, to=72, textvariable=font_size, width=8,
    ))
    row(3, "config.general.record_duration", ttk.Spinbox(
        body, from_=5, to=60, textvariable=duration, width=8,
    ))
    row(4, "config.general.save_audio", ttk.Checkbutton(
        body, variable=save_audio, text=t("config.general.save_audio_toggle"),
    ))
    ttk.Label(body, text=t("config.protected.restart_later"), wraplength=480).grid(
        row=5, column=0, columnspan=2, sticky="w", pady=6,
    )
    ttk.Label(body, text=t("config.general.save_audio_desc"), wraplength=480).grid(
        row=6, column=0, columnspan=2, sticky="w", pady=6,
    )

    ttk.Label(body, text=t("store.settings_hint"), wraplength=480).grid(
        row=7, column=0, columnspan=2, sticky="w", pady=6,
    )

    saved = False

    def save() -> None:
        nonlocal saved
        try:
            selected_theme = next(mode for mode, label in themes.items() if label == theme.get())
            preferences = build_protected_preferences(
                language=language.get(),
                theme_mode=selected_theme,
                font_size=font_size.get(),
                save_audio=save_audio.get(),
                duration=duration.get(),
            )
        except (DataStoreError, TclError, StopIteration):
            messagebox.showerror(t("error.generic"), t("config.protected.invalid"), parent=dlg)
            return
        try:
            store.save(snapshot, preferences)
        except DataStoreError:
            messagebox.showerror(t("error.generic"), t("config.protected.unavailable"), parent=dlg)
            return
        saved = True
        dlg.destroy()

    buttons = ttk.Frame(body)
    buttons.grid(row=8, column=0, columnspan=2, pady=10)
    ttk.Button(buttons, text=t("config.save"), command=save).pack(side="left", padx=6)
    ttk.Button(buttons, text=t("config.cancel"), command=dlg.destroy).pack(side="left", padx=6)
    dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
    dlg.update_idletasks()
    place_window_centered(
        dlg, width=max(520, dlg.winfo_reqwidth()), height=dlg.winfo_reqheight(),
    )
    dlg.grab_set()
    parent.wait_window(dlg)
    return saved
