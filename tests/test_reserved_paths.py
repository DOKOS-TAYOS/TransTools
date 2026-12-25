"""Reserved-path compatibility checks without touching actual device files."""

from __future__ import annotations

import ntpath
from pathlib import PurePosixPath, PureWindowsPath

import pytest

from core.protected_profile_selection import _is_reserved_path


@pytest.mark.parametrize("name", ["NUL.ttbackup", "CON.ttbackup", "COM1.ttbackup", "LPT9.ttbackup"])
def test_windows_reserved_device_names_remain_rejected(name: str) -> None:
    assert _is_reserved_path(PureWindowsPath("C:/backups", name))


def test_normal_windows_and_posix_names_remain_allowed() -> None:
    assert not _is_reserved_path(PureWindowsPath("C:/backups/profile.ttbackup"))
    assert not _is_reserved_path(PurePosixPath("/backups/NUL.ttbackup"))


def test_modern_api_takes_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[PureWindowsPath] = []

    def modern(path: PureWindowsPath) -> bool:
        seen.append(path)
        return True

    def legacy(_path: PureWindowsPath) -> bool:
        pytest.fail("The deprecated pathlib API must not be used when isreserved exists.")

    monkeypatch.setattr(ntpath, "isreserved", modern, raising=False)
    monkeypatch.setattr(PureWindowsPath, "is_reserved", legacy, raising=False)
    path = PureWindowsPath("C:/backups/profile.ttbackup")
    assert _is_reserved_path(path)
    assert seen == [path]
    assert not _is_reserved_path(PurePosixPath("/backups/profile.ttbackup"))
    assert seen == [path]
