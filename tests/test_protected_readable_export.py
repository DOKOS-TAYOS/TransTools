"""Synthetic protected report consent, in-memory rendering and no-clobber publication."""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from tkinter import Tk
from typing import Any, cast
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from openpyxl import load_workbook

from config.protected_preferences import ProtectedPreferences
from config.runtime_preferences import protected_runtime_preferences
from core import exporters, protected_readable_export
from core.protected_profile_selection import SLOTS_DIRECTORY, ProtectedProfileSelection
from core.protected_readable_export import (
    ReadableExportPlan,
    ReadableFormat,
    export_readable,
    review_readable_export,
)
from core.service import AppService
from core.types import VoiceAnalysisResult
from frontend import readable_export
from utils import ConfigError, DataStoreError

_START = date(2026, 3, 2)
_END = date(2026, 3, 4)
_SECRET = "synthetic note only"


class _Protector:
    def __init__(self) -> None:
        self.cipher = Fernet(Fernet.generate_key())

    def wrap(self, key: bytes) -> bytes:
        return self.cipher.encrypt(key)

    def unwrap(self, wrapped: bytes) -> bytes:
        return self.cipher.decrypt(wrapped)


def _registry(root: Path) -> ProtectedProfileSelection:
    (root / SLOTS_DIRECTORY).mkdir(parents=True)
    selection = ProtectedProfileSelection(root, _Protector())
    selection.select_initial(selection.stage_fresh_initial(uuid4(), confirmed=True), confirmed=True)
    return selection


@contextmanager
def _service(tmp_path: Path) -> Iterator[tuple[ProtectedProfileSelection, AppService]]:
    selection = _registry(tmp_path / "registry")
    with protected_runtime_preferences(ProtectedPreferences(language="en")):
        with selection.open_selected_session() as repository:
            service = AppService(repository=repository, contacts_path=tmp_path / "contacts.json")
            service.complete_onboarding(first_name="Synthetic <name> & test")
            service.add_medication_record(_START, False, None, "synthetic", "=1+2")
            service.add_medication_record(_END, False, None, "synthetic", "{=1+2}")
            service.add_medication_record(_END, False, None, "synthetic", "https://example.invalid")
            service.add_medication_record(date(2026, 3, 10), False, None, None, _SECRET)
            analysis = VoiceAnalysisResult(
                pitch_mean_hz=200, pitch_std_hz=10, pitch_min_hz=180, pitch_max_hz=220,
                energy_rms=0.07, mood=[0.5, 0.3, 0.2],
            )
            service.add_voice_record(_START, analysis, None, None)
            service.add_voice_record(_END, analysis, None, None)
            yield selection, service


def _review(
    service: AppService, path: Path, format: ReadableFormat = "csv",
) -> ReadableExportPlan:
    return review_readable_export(
        service, destination=path, format=format, date_from=_START, date_to=_END,
    )


@pytest.mark.parametrize("format", ["csv", "xlsx", "pdf", "png"])
def test_reviewed_export_renders_only_confirmed_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, format: ReadableFormat,
) -> None:
    with _service(tmp_path) as (selection, service):
        destination = tmp_path / ("export." + format)
        before = {p.relative_to(selection.root): p.read_bytes()
                  for p in selection.root.rglob("*.ttstate")}
        plan = _review(service, destination, format)
        assert not destination.exists() and str(destination) not in repr(plan)
        assert str(selection.root) not in repr(plan)
        assert plan.format == format and plan.date_from == _START and plan.date_to == _END

        def no_temp(*_args: Any, **_kwargs: Any) -> Any:
            pytest.fail("Readable renderer attempted to allocate a temporary file.")

        with monkeypatch.context() as patch:
            patch.setattr(tempfile, "mkstemp", no_temp)
            patch.setattr(tempfile, "NamedTemporaryFile", no_temp)
            with pytest.raises(DataStoreError, match="Confirm"):
                export_readable(service, plan, confirmed=False)
            assert not destination.exists()
            export_readable(service, plan, confirmed=True)
        assert {p.name for p in tmp_path.iterdir()} == {"registry", destination.name}
        assert before == {p.relative_to(selection.root): p.read_bytes()
                          for p in selection.root.rglob("*.ttstate")}
        data = destination.read_bytes()
        if format == "csv":
            assert b"voice_samples" in data and b"pitch_mean_hz" not in data
            assert b"2026-03-10" not in data
        elif format == "xlsx":
            with destination.open("rb") as stream:
                workbook = load_workbook(stream)
                try:
                    assert "voz_semanal" in workbook.sheetnames
                    sheet = workbook["medicacion"]
                    rows = list(sheet.iter_rows())
                    idx = next(i for i, cell in enumerate(rows[0]) if cell.value == "notes")
                    cells = [row[idx] for row in rows[1:]]
                    assert sorted(str(cell.value) for cell in cells) == sorted([
                        "=1+2", "{=1+2}", "https://example.invalid",
                    ])
                    assert all(cell.data_type == "s" and cell.hyperlink is None for cell in cells)
                    daily = workbook["resumen_diario"]
                    assert "pitch_mean_hz" not in [cell.value for cell in daily[1]]
                finally:
                    workbook.close()
        elif format == "pdf":
            assert data.startswith(b"%PDF-")
        else:
            assert data.startswith(b"\x89PNG\r\n\x1a\n")
        with pytest.raises(DataStoreError, match="already exists"):
            export_readable(service, plan, confirmed=True)
        assert destination.read_bytes() == data


@pytest.mark.parametrize("separator", [" ", "\n"])
def test_pdf_long_note_wraps_and_paginates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, separator: str,
) -> None:
    from reportlab import rl_config

    # Inspect literal text in uncompressed PDF streams without a new dependency.
    monkeypatch.setattr(rl_config, "pageCompression", 0)
    tokens = [f"NOTE{index:04d}" for index in range(200)]
    note = separator.join(f"{token} café <b>x</b> & texto" for token in tokens)
    note += ' <link href="https://example.invalid">literal</link>'
    with _service(tmp_path) as (selection, service):
        service.add_medication_record(_START, False, None, "synthetic", note)
        before = {
            path.relative_to(selection.root): path.read_bytes()
            for path in selection.root.rglob("*.ttstate")
        }
        destination = tmp_path / "long-note.pdf"
        export_readable(service, _review(service, destination, "pdf"), confirmed=True)

        data = destination.read_bytes()
        assert data.startswith(b"%PDF-")
        assert len(re.findall(rb"/Type\s*/Page\b", data)) >= 2
        assert all(token.encode("ascii") in data for token in tokens)
        assert b"/Subtype /Link" not in data
        assert before == {
            path.relative_to(selection.root): path.read_bytes()
            for path in selection.root.rglob("*.ttstate")
        }


def test_cancellation_and_stale_review_never_build_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _service(tmp_path) as (_, service):
        destination = tmp_path / "report.csv"
        plan = _review(service, destination)
        service.add_medication_record(_END, False, None, None, "new synthetic record")

        def no_frames(*_args: Any, **_kwargs: Any) -> Any:
            pytest.fail("Cancelled or stale review attempted to build dataframes.")

        monkeypatch.setattr(service, "_export_frames_from_state", no_frames)
        with pytest.raises(DataStoreError, match="Confirm"):
            export_readable(service, plan, confirmed=False)
        with pytest.raises(DataStoreError, match="stale"):
            export_readable(service, plan, confirmed=True)
        assert not destination.exists()


def test_readable_export_rejects_bad_paths_and_expired_session(tmp_path: Path) -> None:
    with _service(tmp_path) as (selection, service):
        for bad in (
            selection.root / "report.csv", Path("relative.csv"),
            tmp_path / "report.pdf", tmp_path / "missing" / "report.csv",
        ):
            with pytest.raises(DataStoreError):
                _review(service, bad)
        with pytest.raises(DataStoreError, match="format or interval"):
            review_readable_export(
                service, destination=tmp_path / "backwards.csv", format="csv",
                date_from=_END, date_to=_START,
            )
        path = tmp_path / "existing.csv"
        path.write_bytes(b"synthetic existing contents")
        with pytest.raises(DataStoreError, match="already exists"):
            _review(service, path)
        assert path.read_bytes() == b"synthetic existing contents"
        plan = _review(service, tmp_path / "closed.csv")
    with protected_runtime_preferences(ProtectedPreferences()):
        with pytest.raises(DataStoreError, match="closed"):
            export_readable(service, plan, confirmed=True)
        isolated = AppService(
            repository=selection.open_selected(), contacts_path=tmp_path / "contacts.json",
        )
        with pytest.raises(DataStoreError, match="active protected registry session"):
            _review(isolated, tmp_path / "closed.csv")
    assert not (tmp_path / "closed.csv").exists()


def test_readable_export_rejects_links_and_replaced_parent(tmp_path: Path) -> None:
    external = tmp_path / "external"
    external.mkdir()
    with _service(tmp_path) as (_, service):
        target = external / "report.csv"
        plan = _review(service, target)
        moved = tmp_path / "moved"
        external.rename(moved)
        external.mkdir()
        with pytest.raises(DataStoreError, match="stale"):
            export_readable(service, plan, confirmed=True)
        assert not target.exists() and not (moved / target.name).exists()
        link = tmp_path / "link"
        try:
            link.symlink_to(moved, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("Directory symlinks are unavailable.")
        with pytest.raises(DataStoreError, match="Unsafe"):
            _review(service, link / "report.csv")
        assert not (moved / "report.csv").exists()


def test_destination_race_and_partial_publication_never_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _service(tmp_path) as (_, service):
        target = tmp_path / "raced.csv"
        plan = _review(service, target)
        real_publish = protected_readable_export._publish_readable

        def competing(plan: protected_readable_export.ReadableExportPlan, data: bytes) -> None:
            plan.destination.write_bytes(b"competing synthetic file")
            real_publish(plan, data)

        with monkeypatch.context() as patch:
            patch.setattr(protected_readable_export, "_publish_readable", competing)
            with pytest.raises(DataStoreError, match="publication uncertain"):
                export_readable(service, plan, confirmed=True)
        assert target.read_bytes() == b"competing synthetic file"
        incomplete = tmp_path / "incomplete.csv"
        plan = _review(service, incomplete)

        def fail_flush(_fd: int) -> None:
            raise OSError("synthetic private diagnostic")

        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", fail_flush)
            with pytest.raises(DataStoreError, match="publication uncertain") as error:
                export_readable(service, plan, confirmed=True)
            assert "synthetic private diagnostic" not in str(error.value)
        assert incomplete.is_file() and incomplete.stat().st_size > 0
        with pytest.raises(DataStoreError, match="already exists"):
            export_readable(service, plan, confirmed=True)


def test_confirm_dialog_negative_default_scope_and_bounded_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _service(tmp_path) as (_, service):
        messages: list[str] = []
        answers = iter([False, True])
        destination = tmp_path / "report.csv"
        parent = cast(Tk, object())  # Tk interaction is mocked; no display is needed.

        def ask(_title: str, message: str, **kwargs: Any) -> bool:
            assert kwargs["default"] == readable_export.messagebox.NO
            assert kwargs["parent"] is parent
            assert str(destination) in message and "NOT be encrypted" in message
            assert "2026-03-02" in message and "2026-03-04" in message
            return next(answers)

        def fail(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError(_SECRET)

        monkeypatch.setattr(readable_export.messagebox, "askyesno", ask)
        monkeypatch.setattr(
            readable_export.messagebox, "showerror",
            lambda _title, message, **_kw: messages.append(message),
        )
        monkeypatch.setattr(protected_readable_export, "_render_readable", fail)
        assert not readable_export.run_protected_readable_export(
            parent, service, destination=destination, format="csv",
            date_from=_START, date_to=_END,
        )
        assert not messages and not destination.exists()
        assert not readable_export.run_protected_readable_export(
            parent, service, destination=destination, format="csv",
            date_from=_START, date_to=_END,
        )
        assert len(messages) == 1 and _SECRET not in messages[0] and not destination.exists()


def test_legacy_exporters_refuse_protected_runtime(tmp_path: Path) -> None:
    with protected_runtime_preferences(ProtectedPreferences()):
        for exporter, suffix in (
            (exporters.export_to_csv, "csv"), (exporters.export_to_excel, "xlsx"),
            (exporters.export_to_pdf, "pdf"), (exporters.export_to_png, "png"),
        ):
            destination = tmp_path / ("legacy." + suffix)
            with pytest.raises(ConfigError):
                exporter({}, destination)
            assert not destination.exists()


def test_revision_changes_while_rendering_refuse_final_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _service(tmp_path) as (_, service):
        destination = tmp_path / "report.csv"
        plan = _review(service, destination)
        original = protected_readable_export._render_readable

        def changing(*args: Any, **kwargs: Any) -> bytes:
            data = original(*args, **kwargs)
            service.add_medication_record(_END, False, None, None, "synthetic later edit")
            return data

        monkeypatch.setattr(protected_readable_export, "_render_readable", changing)
        with pytest.raises(DataStoreError, match="stale"):
            export_readable(service, plan, confirmed=True)
        assert not destination.exists()


@pytest.mark.parametrize("format", ["csv", "xlsx"])
def test_store_readable_report_excludes_automatic_mood(
    tmp_path: Path,
    format: ReadableFormat,
) -> None:
    with _service(tmp_path) as (_, historical):
        # The previous source API seeded historical automatic scores.
        service = AppService(
            repository=historical.repository,
            contacts_path=historical.contacts_path,
            automatic_mood_enabled=False,
        )
        assert service.get_state()["records"]["voice"][0]["mood_auto"]
        destination = tmp_path / ("store." + format)
        plan = _review(service, destination, format)
        export_readable(service, plan, confirmed=True)
        if format == "csv":
            header = destination.read_text(encoding="utf-8").splitlines()[0]
            assert "voice_energy_avg" in header
            assert "voice_mood_" not in header
            assert "pitch_mean_hz" not in header
        else:
            workbook = load_workbook(destination, read_only=True)
            try:
                daily = next(workbook["resumen_diario"].values)
                weekly = next(workbook["voz_semanal"].values)
                assert "voice_energy_avg" in daily
                assert not any(str(col).startswith("voice_mood_") for col in daily)
                assert "pitch_mean_hz" in weekly
                assert "energy_rms" in weekly
                assert not any(str(col).startswith("mood_") for col in weekly)
            finally:
                workbook.close()
        # The reports are projections, not changes to the complete backup data.
        assert service.get_state()["records"]["voice"][0]["mood_auto"]
