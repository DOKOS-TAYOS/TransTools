"""Bounded protected-mode UI errors, preserving legacy messages outside the scope."""

from __future__ import annotations

from tkinter import Tk, messagebox
from types import TracebackType
from typing import Literal

from config.runtime_preferences import get_active_protected_preferences
from i18n import t

ErrorAction = Literal["save", "export"]
_PROTECTED_ERROR_KEYS: dict[ErrorAction, str] = {
    "save": "error.protected.save",
    "export": "error.protected.export",
}


def operation_error_message(error: BaseException, action: ErrorAction) -> str:
    """Do not evaluate an exception's text or arguments in protected mode."""
    if get_active_protected_preferences() is not None:
        return t(_PROTECTED_ERROR_KEYS[action])
    return str(error)


def install_protected_callback_handler(root: Tk) -> None:
    """Replace Tk's default traceback reporter only on a protected root.

    The reporter never formats the exception or traceback. A failed report
    requests mainloop exit, rather than dumping a second traceback or forcibly
    destroying a root that may still own a worker. The existing mainloop
    finally block is responsible for closing windows and joining jobs.
    """
    if get_active_protected_preferences() is None:
        return
    reporting = False

    def report(
        exc: type[BaseException], val: BaseException, tb: TracebackType | None,
    ) -> None:
        nonlocal reporting
        if reporting:
            return
        reporting = True
        try:
            messagebox.showerror(t("error.generic"), t("error.protected.callback"), parent=root)
        except BaseException:
            # Last-resort reporting must not itself print private exceptions.
            try:
                root.quit()
            except BaseException:
                pass
        finally:
            reporting = False

    root.report_callback_exception = report
