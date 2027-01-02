"""Regression tests for the Windows setup shortcut, without executing the target."""

from __future__ import annotations

import base64
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import patch

from bootstrap.runtime import build_project_paths
from bootstrap.setup_workflow import _create_windows_shortcut, _default_runner


class WindowsShortcutTests(unittest.TestCase):
    def test_paths_are_transferred_as_data(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cases = (
                ("User with spaces", "Project with spaces"),
                ("O'Brien", "L'atelier & $[test]; (notes)"),
                ("María’s home", "Project ` & # % [ñ]"),
            )
            for home_name, project_name in cases:
                with self.subTest(home=home_name, project=project_name):
                    home = root / home_name
                    paths = build_project_paths(root / project_name, platform_name="win32")
                    commands: list[tuple[str, ...]] = []

                    def runner(
                        command: Sequence[str], cwd: Path
                    ) -> subprocess.CompletedProcess[str]:
                        self.assertEqual(cwd, paths.root_dir)
                        commands.append(tuple(command))
                        return subprocess.CompletedProcess(command, 0, "", "")

                    reporter = io.StringIO()
                    with patch.object(Path, "home", return_value=home):
                        _create_windows_shortcut(paths, runner, reporter)

                    self.assertEqual(len(commands), 1)
                    self.assertEqual(
                        commands[0][:-1],
                        ("powershell", "-NoProfile", "-NonInteractive", "-Command"),
                    )
                    script = commands[0][-1]
                    match = re.search(r"FromBase64String\('([A-Za-z0-9+/=]+)'\)", script)
                    self.assertIsNotNone(match)
                    assert match is not None
                    data = json.loads(base64.b64decode(match[1], validate=True))
                    expected = {
                        "shortcut": str(home / "Desktop" / "TransTools.lnk"),
                        "target": str(paths.root_dir / "bin" / "run.bat"),
                        "working_directory": str(paths.root_dir),
                    }
                    self.assertEqual(data, expected)
                    self.assertTrue(all(value not in script for value in expected.values()))
                    self.assertIn("CreateShortcut($Paths.shortcut)", script)
                    self.assertIn("$Shortcut.TargetPath = $Paths.target", script)
                    self.assertIn("$Shortcut.WorkingDirectory = $Paths.working_directory", script)
                    self.assertIn("Desktop shortcut created.", reporter.getvalue())

    def test_shortcut_failure_is_nonfatal(self) -> None:
        paths = build_project_paths(Path("."), platform_name="win32")

        def runner(command: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, 1, "", "COM failure")

        reporter = io.StringIO()
        _create_windows_shortcut(paths, runner, reporter)
        self.assertIn("Warning: desktop shortcut could not be created.", reporter.getvalue())
        self.assertIn("COM failure", reporter.getvalue())

    @unittest.skipUnless(sys.platform == "win32", "Requires Windows PowerShell and WScript.Shell")
    def test_real_shortcut_preserves_literal_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home = root / "O'Brien & user"
            (home / "Desktop").mkdir(parents=True)
            project = root / "L'atelier & $[notes]; (ñ)"
            target = project / "bin" / "run.bat"
            target.parent.mkdir(parents=True)
            target.write_text("@echo off\n", encoding="utf-8")
            paths = build_project_paths(project, platform_name="win32")
            reporter = io.StringIO()
            with patch.object(Path, "home", return_value=home):
                _create_windows_shortcut(paths, _default_runner, reporter)

            shortcut = home / "Desktop" / "TransTools.lnk"
            self.assertTrue(shortcut.is_file(), reporter.getvalue())
            # Read back the shortcut using a fixed script and an environment variable;
            # never start the shortcut, the target, or the user's real desktop.
            inspect_command = (
                "$ErrorActionPreference = 'Stop'; "
                "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
                "$shell = New-Object -ComObject WScript.Shell; "
                "$link = $shell.CreateShortcut($env:TT_TEST_SHORTCUT); "
                "[PSCustomObject]@{target=$link.TargetPath;"
                "working_directory=$link.WorkingDirectory;"
                "description=$link.Description} | ConvertTo-Json -Compress"
            )
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", inspect_command],
                env={**os.environ, "TT_TEST_SHORTCUT": str(shortcut)},
                cwd=paths.root_dir,
                capture_output=True,
                encoding="utf-8-sig",
                check=True,
            )
            data = json.loads(result.stdout)
            self.assertEqual(Path(data["target"]).resolve(), target.resolve())
            self.assertEqual(Path(data["working_directory"]).resolve(), paths.root_dir)
            self.assertEqual(data["description"], "TransTools")


if __name__ == "__main__":
    unittest.main()
