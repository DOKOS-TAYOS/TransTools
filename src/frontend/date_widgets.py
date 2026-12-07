"""Native Tkinter calendars and date inputs."""

from __future__ import annotations

from calendar import Calendar
from collections.abc import Callable, Mapping
from datetime import date, datetime
from tkinter import Button, Misc, TclError, Toplevel, ttk
from typing import Any

from config import UI_STYLE
from config.env import get_env_from_schema
from frontend.input_widgets import create_entry

_MONTHS = {
    "en_US": (
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ),
    "es_ES": (
        "enero", "febrero", "marzo", "abril", "mayo", "junio",
        "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
    ),
}
_WEEKDAYS = {
    "en_US": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
    "es_ES": ("Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"),
}


def get_calendar_locale() -> str:
    """Return the calendar locale from the configured application language."""
    language = str(get_env_from_schema("LANGUAGE")).strip().lower()
    return "en_US" if language == "en" else "es_ES"


def calendar_weeks(year: int, month: int) -> list[list[int]]:
    """Return Monday-first weeks, with zeros outside the displayed month."""
    return Calendar(firstweekday=0).monthdayscalendar(year, month)


def shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    """Navigate by months without crossing the supported date range."""
    index = max(0, min(9999 * 12 - 1, (year - 1) * 12 + month - 1 + delta))
    year_index, month_index = divmod(index, 12)
    return year_index + 1, month_index + 1


class CalendarView(ttk.Frame):
    """Month view with date selection and optional activity indicators."""

    def __init__(
        self,
        parent: Misc,
        *,
        selected: date | None = None,
        activity: Mapping[date, str] | None = None,
        on_select: Callable[[date], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._selected = selected or date.today()
        self._year = self._selected.year
        self._month = self._selected.month
        self._activity = dict(activity or {})
        self._on_select = on_select
        self._locale = get_calendar_locale()

        header = ttk.Frame(self)
        header.pack(fill="x")
        header.columnconfigure(2, weight=1)
        self._navigation: list[tuple[ttk.Button, int]] = []
        for column, label, delta in ((0, "«", -12), (1, "‹", -1), (3, "›", 1), (4, "»", 12)):
            button = ttk.Button(
                header, text=label, width=3, command=lambda step=delta: self._navigate(step)
            )
            button.grid(row=0, column=column, sticky="ew")
            self._navigation.append((button, delta))
        self._heading = ttk.Label(header, anchor="center")
        self._heading.grid(row=0, column=2, sticky="ew", padx=4)
        self._days = ttk.Frame(self)
        self._days.pack(fill="x")
        self._status = ttk.Label(self, anchor="w", wraplength=250)
        if self._activity:
            self._status.pack(fill="x", pady=(4, 0))
        self._render()

    def get_selected_date(self) -> date:
        """Return the selected day, independently of the visible month."""
        return self._selected

    def select(self, day: date) -> None:
        """Select a day, reveal its month and notify the consumer."""
        self._selected = day
        self._year, self._month = day.year, day.month
        self._render()
        self.event_generate("<<CalendarSelected>>")
        if self._on_select is not None:
            self._on_select(day)

    def _navigate(self, delta: int) -> None:
        self._year, self._month = shift_month(self._year, self._month, delta)
        self._render()

    def _show_activity(self, day: date) -> None:
        self._status.configure(text=self._activity.get(day, ""))

    def _render(self) -> None:
        self._heading.configure(text=f"{_MONTHS[self._locale][self._month - 1]} {self._year}")
        for button, delta in self._navigation:
            at_boundary = shift_month(self._year, self._month, delta) == (self._year, self._month)
            button.state(["disabled"] if at_boundary else ["!disabled"])
        for child in self._days.winfo_children():
            child.destroy()
        for column, name in enumerate(_WEEKDAYS[self._locale]):
            self._days.columnconfigure(column, weight=1)
            ttk.Label(self._days, text=name, anchor="center").grid(
                row=0, column=column, sticky="ew"
            )
        font = (UI_STYLE["font_family"], int(UI_STYLE["font_size"]))
        weeks = calendar_weeks(self._year, self._month)
        weeks += [[0] * 7 for _ in range(6 - len(weeks))]
        for row, week in enumerate(weeks, start=1):
            for column, number in enumerate(week):
                if not number:
                    ttk.Label(self._days, width=4).grid(row=row, column=column, sticky="nsew")
                    continue
                day = date(self._year, self._month, number)
                active = day in self._activity
                selected = day == self._selected
                background = UI_STYLE["calendar_activity_bg" if active else "button_bg"]
                foreground = UI_STYLE["calendar_activity_fg" if active else "fg"]
                label = f"{number}*" if active else str(number)
                button = Button(
                    self._days,
                    text=label,
                    width=4,
                    font=font,
                    background=background,
                    foreground=foreground,
                    activebackground=background,
                    activeforeground=foreground,
                    relief="sunken" if selected else "raised",
                    borderwidth=2,
                    highlightthickness=1,
                    highlightbackground=UI_STYLE["bg"],
                    highlightcolor=foreground,
                    command=lambda value=day: self.select(value),
                )
                button.grid(row=row, column=column, sticky="nsew")
                if active:
                    button.bind("<Enter>", lambda _event, value=day: self._show_activity(value))
                    button.bind("<Leave>", lambda _event: self._show_activity(self._selected))
        self._show_activity(self._selected)


class NativeDateEntry(ttk.Frame):
    """Editable ISO date with a native month-picker popup."""

    def __init__(self, parent: Misc, width: int = 12) -> None:
        super().__init__(parent)
        self._entry = create_entry(self, width=width)
        self._entry.pack(side="left", fill="x", expand=True)
        ttk.Button(self, text="▾", width=3, command=self._toggle_popup).pack(side="left")
        self._popup: Toplevel | None = None
        self._last_notified = date.today()
        self.set_date(self._last_notified)
        self._entry.bind("<Return>", self._notify_typed_date)
        self._entry.bind("<FocusOut>", self._notify_typed_date)

    def get(self) -> str:
        """Return the editable date text."""
        return self._entry.get()

    def delete(self, start: int, end: int | str) -> None:
        """Delete text from the underlying entry."""
        self._entry.delete(start, end)

    def insert(self, index: int, value: str) -> None:
        """Insert text into the underlying entry."""
        self._entry.insert(index, value)

    def get_date(self) -> date:
        """Parse the date, rejecting blank or invalid values."""
        return datetime.strptime(self.get().strip(), "%Y-%m-%d").date()

    def set_date(self, value: date) -> None:
        """Set a date without emitting a user-selection event."""
        self.delete(0, "end")
        self.insert(0, value.isoformat())
        self._last_notified = value

    def _notify_typed_date(self, _event: Any = None) -> None:
        try:
            value = self.get_date()
        except ValueError:
            return
        if value != self._last_notified:
            self._last_notified = value
            self.event_generate("<<DateEntrySelected>>")

    def _close_popup(self) -> None:
        popup, self._popup = self._popup, None
        if popup is not None:
            popup.destroy()

    def _select_date(self, day: date) -> None:
        self.set_date(day)
        self._close_popup()
        self._entry.focus_set()
        self.event_generate("<<DateEntrySelected>>")

    def _toggle_popup(self) -> None:
        if self._popup is not None:
            self._close_popup()
            return
        try:
            initial = self.get_date()
        except ValueError:
            initial = date.today()
        popup = Toplevel(self)
        self._popup = popup
        popup.withdraw()
        popup.title("Calendar" if get_calendar_locale() == "en_US" else "Calendario")
        popup.transient(self.winfo_toplevel())
        popup.resizable(False, False)
        popup.protocol("WM_DELETE_WINDOW", self._close_popup)
        popup.bind("<Escape>", lambda _event: self._close_popup())
        CalendarView(popup, selected=initial, on_select=self._select_date).pack(padx=6, pady=6)
        popup.update_idletasks()
        width, height = popup.winfo_reqwidth(), popup.winfo_reqheight()
        x = max(0, min(self.winfo_rootx(), popup.winfo_screenwidth() - width))
        below = self.winfo_rooty() + self.winfo_height()
        y = below if below + height <= popup.winfo_screenheight() else self.winfo_rooty() - height
        y = max(0, min(y, popup.winfo_screenheight() - height))
        popup.geometry(f"+{x}+{y}")
        popup.deiconify()
        try:
            popup.focus_set()
        except TclError:
            pass


class DateEntryAdapter:
    """Expose the shared date-input interface to existing dialogs."""

    def __init__(self, widget: Any, fallback: bool = False) -> None:
        self.widget = widget
        self.fallback = fallback

    def grid(self, **kwargs: Any) -> None:
        """Proxy grid call to widget."""
        self.widget.grid(**kwargs)

    def pack(self, **kwargs: Any) -> None:
        """Proxy pack call to widget."""
        self.widget.pack(**kwargs)

    def get_date(self) -> date:
        """Read selected date."""
        if self.fallback:
            return datetime.strptime(self.widget.get().strip(), "%Y-%m-%d").date()
        return self.widget.get_date()

    def set_date(self, value: date) -> None:
        """Set selected date."""
        if self.fallback:
            self.widget.delete(0, "end")
            self.widget.insert(0, value.isoformat())
            return
        self.widget.set_date(value)

    def clear(self) -> None:
        """Clear the current date text."""
        self.widget.delete(0, "end")

    def get_optional_date(self) -> date | None:
        """Read selected date or return None when the field is blank."""
        if not str(self.widget.get()).strip():
            return None
        return self.get_date()

    def set_optional_date(self, value: date | None) -> None:
        """Set selected date or clear the field when value is None."""
        if value is None:
            self.clear()
            return
        self.set_date(value)


def create_date_entry(parent: Misc, width: int = 12) -> DateEntryAdapter:
    """Create the native date input with an editable ISO value."""
    return DateEntryAdapter(NativeDateEntry(parent, width=width))
