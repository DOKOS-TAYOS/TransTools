"""Affirmative, per-file unencrypted report consent for protected sessions."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from tkinter import Tk, Toplevel, messagebox

from core.protected_readable_export import ReadableFormat, export_readable, review_readable_export
from core.service import AppService
from i18n import t


def run_protected_readable_export(
    parent: Tk | Toplevel | None, service: AppService, *, destination: Path,
    format: ReadableFormat, date_from: date, date_to: date,
) -> bool:
    """Return true only for verified publication; cancellation writes nothing."""
    try:
        plan = review_readable_export(
            service, destination=destination, format=format, date_from=date_from, date_to=date_to,
        )
        confirmed = messagebox.askyesno(
            t("data.readable_export_title"),
            t(
                "data.readable_export_consent",
                format=plan.format.upper(), scope=t("data.readable_export_scope." + plan.format),
                start=plan.date_from.isoformat(), end=plan.date_to.isoformat(),
                destination=str(plan.destination),
            ),
            parent=parent, default=messagebox.NO,
        )
        if confirmed is not True:
            return False
        export_readable(service, plan, confirmed=True)
        return True
    except Exception:
        # Never stringify a third-party error or log the destination/private data.
        messagebox.showerror(
            t("error.generic"), t("data.readable_export_failed"), parent=parent,
        )
        return False
