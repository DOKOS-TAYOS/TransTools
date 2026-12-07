"""Regression tests for the dependency-free calendar."""

from __future__ import annotations

import ast
import tomllib
from datetime import date
from tkinter import TclError, Tk

import pytest
from conftest import ROOT

from frontend.date_widgets import CalendarView, NativeDateEntry, calendar_weeks, shift_month


def test_calendar_weeks_and_month_navigation() -> None:
    assert calendar_weeks(2024, 2)[-1] == [26, 27, 28, 29, 0, 0, 0]
    assert calendar_weeks(2023, 2)[-1] == [27, 28, 0, 0, 0, 0, 0]
    assert shift_month(2026, 12, 1) == (2027, 1)
    assert shift_month(2026, 1, -1) == (2025, 12)
    assert shift_month(2026, 6, 12) == (2027, 6)
    assert shift_month(1, 1, -12) == (1, 1)
    assert shift_month(9999, 12, 12) == (9999, 12)


def test_no_calendar_dependency_or_import() -> None:
    manifest = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert not any("tkcalendar" in req.lower() for req in manifest["project"]["dependencies"])
    assert "tkcalendar" not in (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    for path in (ROOT / "src").rglob("*.py"):
        module = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(module):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "tkcalendar" for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "tkcalendar"


def test_native_calendar_and_date_entry() -> None:
    try:
        root = Tk()
    except TclError:
        pytest.skip("Tk display unavailable")
    try:
        root.withdraw()
        selected: list[date] = []
        leap_day = date(2024, 2, 29)
        view = CalendarView(
            root, selected=leap_day, activity={leap_day: "test"}, on_select=selected.append
        )
        view.pack()
        assert view.get_selected_date() == leap_day
        view.select(date(2024, 3, 1))
        assert selected == [date(2024, 3, 1)]

        entry = NativeDateEntry(root)
        entry.pack()
        entry.set_date(leap_day)
        assert entry.get() == "2024-02-29"
        assert entry.get_date() == leap_day
        entry.delete(0, "end")
        assert entry.get() == ""
        with pytest.raises(ValueError):
            entry.get_date()
        entry.insert(0, "2023-02-29")
        with pytest.raises(ValueError):
            entry.get_date()
        entry._toggle_popup()
        root.update_idletasks()
        assert entry._popup is not None
        entry._select_date(leap_day)
        assert entry._popup is None
        assert entry.get_date() == leap_day
    finally:
        root.destroy()
