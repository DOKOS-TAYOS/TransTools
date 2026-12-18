"""Reviewed readable report export from an active protected registry session.

The only intended plaintext disk output is the explicitly confirmed new file.
This is not a filesystem sandbox or a guarantee against native diagnostics,
hostile same-account races, interrupted publication or secure memory erasure.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import Literal

import pandas as pd

from config.runtime_preferences import get_active_protected_preferences
from core.active_profile_crypto import MAX_PLAINTEXT_BYTES
from core.exporters import _render_pdf, _render_png
from core.protected_repository import ProtectedApplicationRepository, _LoadedState
from core.service import AppService
from utils import DataStoreError

ReadableFormat = Literal["csv", "xlsx", "pdf", "png"]
_FORMATS = {"csv", "xlsx", "pdf", "png"}


@dataclass(frozen=True)
class ReadableExportPlan:
    """One exact report format, interval, destination and authenticated revision."""

    format: ReadableFormat
    date_from: date
    date_to: date
    destination: Path = field(repr=False)
    registry_root: Path = field(repr=False)
    revision: str = field(repr=False)
    parent_identity: tuple[tuple[int, int], ...] = field(repr=False)
    repository: ProtectedApplicationRepository = field(repr=False)


def _require_session(service: AppService) -> ProtectedApplicationRepository:
    if (
        get_active_protected_preferences() is None
        or not isinstance(service.repository, ProtectedApplicationRepository)
    ):
        raise DataStoreError("Readable export requires a protected application session.")
    return service.repository


def _directory_identity(path: Path) -> tuple[tuple[int, int], ...]:
    identities: list[tuple[int, int]] = []
    for parent in (*reversed(path.parents), path):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise DataStoreError("Unsafe readable export directory.")
        identities.append((info.st_dev, info.st_ino))
    return tuple(identities)


def _destination(
    destination: Path, format: ReadableFormat, registry: Path,
) -> tuple[Path, tuple[tuple[int, int], ...]]:
    if (
        not isinstance(destination, Path) or not destination.is_absolute()
        or ".." in destination.parts or destination.suffix.lower() != "." + format
        or ":" in destination.name or destination.is_reserved()
        or destination.name.endswith((" ", "."))
    ):
        raise DataStoreError("Choose an explicit absolute report file.")
    identities = _directory_identity(destination.parent)
    canonical = destination.parent.resolve(strict=True) / destination.name
    if canonical.is_relative_to(registry):
        raise DataStoreError("Readable export must be outside the protected registry.")
    if _directory_identity(canonical.parent) != identities:
        raise DataStoreError("Readable export directory changed; review again.")
    try:
        canonical.lstat()
    except FileNotFoundError:
        return canonical, identities
    raise DataStoreError("Readable export file already exists; choose a different file.")


def review_readable_export(
    service: AppService, *, destination: Path, format: ReadableFormat,
    date_from: date, date_to: date,
) -> ReadableExportPlan:
    """Authenticate and review scope without generating frames or writing output."""
    try:
        if (
            format not in _FORMATS or type(date_from) is not date or type(date_to) is not date
            or date_from > date_to
        ):
            raise DataStoreError("Invalid readable export format or interval.")
        repository = _require_session(service)
        registry, revision = repository._readable_export_session()
        canonical, identities = _destination(destination, format, registry)
        return ReadableExportPlan(
            format, date_from, date_to, canonical, registry, revision, identities, repository,
        )
    except DataStoreError:
        raise
    except Exception:
        raise DataStoreError("Readable export review could not be completed.") from None


def _render_readable(
    frames: dict[str, pd.DataFrame], format: ReadableFormat, profile_name: str | None,
) -> bytes:
    """Render to memory only, with no legacy error reporting or worksheet tempfiles."""
    with BytesIO() as buffer:
        if format == "csv":
            data = frames.get("resumen_diario", pd.DataFrame()).to_csv(index=False).encode("utf-8")
        elif format == "xlsx":
            # openpyxl writes worksheet XML to temporary files even with BytesIO.
            # XlsxWriter's explicit in_memory option avoids this. Never fall back.
            # Treat untrusted notes as literal text rather than formulas or links.
            with pd.ExcelWriter(
                buffer, engine="xlsxwriter",
                engine_kwargs={"options": {
                    "in_memory": True, "strings_to_formulas": False,
                    "strings_to_urls": False, "strings_to_numbers": False,
                }},
            ) as writer:
                for sheet, frame in frames.items():
                    frame.to_excel(writer, sheet_name=sheet[:31], index=False)
            data = buffer.getvalue()
        elif format == "png":
            _render_png(frames, buffer)
            data = buffer.getvalue()
        elif format == "pdf":
            _render_pdf(frames, buffer, profile_name)
            data = buffer.getvalue()
        else:
            raise DataStoreError("Unsupported readable export format.")
    if not data or len(data) > MAX_PLAINTEXT_BYTES:
        raise DataStoreError("Readable export is empty or too large.")
    return data


def _file_identity(info: os.stat_result) -> tuple[int, int]:
    if (
        not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & 0x400
    ):
        raise DataStoreError("Unsafe readable export file.")
    return info.st_dev, info.st_ino


def _publish_readable(plan: ReadableExportPlan, data: bytes) -> None:
    """Create just the final explicit file, never overwrite or automatically remove it."""
    fd = os.open(
        plan.destination,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0),
        0o600,
    )
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            identity = _file_identity(os.fstat(fd))
            stream.write(data)
            stream.flush()
            os.fsync(fd)
        if (
            _directory_identity(plan.destination.parent) != plan.parent_identity
            or _file_identity(plan.destination.lstat()) != identity
        ):
            raise DataStoreError("Readable export destination changed.")
        with plan.destination.open("rb") as stream:
            if _file_identity(os.fstat(stream.fileno())) != identity:
                raise DataStoreError("Readable export destination changed.")
            if stream.read(len(data) + 1) != data:
                raise DataStoreError("Readable export could not be verified.")
        if _file_identity(plan.destination.lstat()) != identity:
            raise DataStoreError("Readable export destination changed.")
    finally:
        os.close(fd)


def export_readable(
    service: AppService, plan: ReadableExportPlan, *, confirmed: bool,
) -> None:
    """Generate only after affirmative consent and a fresh exact review.

    Any publication error may leave a readable partial file at the chosen path;
    preserve it for review, never auto-retry, overwrite or silently remove it.
    """
    if confirmed is not True:
        raise DataStoreError("Confirm the reviewed unencrypted export.")
    if type(plan) is not ReadableExportPlan:
        raise DataStoreError("Review the readable export before confirmation.")
    try:
        current = review_readable_export(
            service, destination=plan.destination, format=plan.format,
            date_from=plan.date_from, date_to=plan.date_to,
        )
        if current != plan:
            raise DataStoreError("Readable export review is stale; review again.")
        state = current.repository.load()
        if not isinstance(state, _LoadedState) or state.revision != plan.revision:
            raise DataStoreError("Readable export review is stale; review again.")
        try:
            frames = service._export_frames_from_state(state, plan.date_from, plan.date_to)
            name = state["profile"].get("first_name") if plan.format == "pdf" else None
            data = _render_readable(frames, plan.format, name)
        except Exception:
            raise DataStoreError("Readable export could not be generated.") from None
        if review_readable_export(
            service, destination=plan.destination, format=plan.format,
            date_from=plan.date_from, date_to=plan.date_to,
        ) != plan:
            raise DataStoreError("Readable export review is stale; review again.")
    except DataStoreError:
        raise
    except Exception:
        raise DataStoreError("Readable export could not be generated.") from None
    try:
        _publish_readable(plan, data)
    except Exception:
        raise DataStoreError(
            "Readable export publication uncertain; inspect the chosen file before retrying."
        ) from None
