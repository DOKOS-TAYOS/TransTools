"""Medication reminder behavior tests."""

from __future__ import annotations

from datetime import date

import pytest

import i18n
from core.service import AppService


def test_due_medication_alerts_show_today_and_compact_history(app_service) -> None:
    """App should show today's due message plus one compact overdue summary."""
    app_service.complete_onboarding(
        first_name="Alex",
        next_medication_date="2026-03-01",
        medication_every_days=1,
        medication_dose="2 mg",
    )

    alerts = app_service.get_due_alerts(today=date(2026, 3, 6))
    assert len(alerts) == 2
    assert alerts[0] == (
        "No consta una toma de medicación registrada para la fecha programada de hoy."
    )
    assert alerts[1] == (
        "Fechas programadas de medicación sin toma registrada desde 2026-03-01: 5."
    )


def test_due_medication_alerts_stay_bounded_for_long_backlogs(app_service) -> None:
    """Long overdue medication history should not create one message per missed day."""
    app_service.complete_onboarding(
        first_name="Alex",
        next_medication_date="2026-01-01",
        medication_every_days=1,
        medication_dose="2 mg",
    )

    alerts = app_service.get_due_alerts(today=date(2026, 3, 6))

    assert len(alerts) == 2
    assert "2026-01-01" in alerts[1]


def test_no_alert_for_taken_day(app_service) -> None:
    """Taken medication day should not trigger overdue warning."""
    app_service.complete_onboarding(
        first_name="Alex",
        next_medication_date="2026-03-06",
        medication_every_days=1,
        medication_dose="2 mg",
    )
    app_service.add_medication_record(
        target_date=date(2026, 3, 6),
        taken=True,
        hour="09:00",
        dose="2 mg",
        notes=None,
    )
    alerts = app_service.get_due_alerts(today=date(2026, 3, 6))
    assert not any("medicación" in a.lower() for a in alerts)

def test_english_alerts_describe_logs_not_dose_instructions(
    app_service: AppService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(i18n, "_current_lang", "en")
    app_service.complete_onboarding(
        first_name="Synthetic",
        next_medication_date="2026-03-01",
        medication_every_days=2,
    )
    app_service.add_medication_record(date(2026, 3, 1), True, None, None, None)
    app_service.add_medication_record(date(2026, 3, 3), False, None, None, None)
    assert app_service.get_due_alerts(today=date(2026, 3, 5)) == [
        "No medication dose is logged as taken for today's scheduled date.",
        "Scheduled medication dates without a logged dose taken since 2026-03-03: 1.",
    ]
    assert app_service.get_due_alerts(today=date(2026, 2, 28)) == []
