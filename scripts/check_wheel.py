"""Verify a built standalone wheel against tracked sources and resource bytes."""

from __future__ import annotations

import argparse
import subprocess
import tomllib
from pathlib import Path
from zipfile import ZipFile


def check_wheel(root: Path, wheel: Path) -> int:
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    dist = f"transtools-{project['version']}.dist-info/"
    if wheel.name != f"transtools-{project['version']}-py3-none-any.whl":
        raise ValueError("Unexpected standalone wheel name or tag")
    tracked = (
        subprocess.check_output(
            ["git", "-C", str(root), "ls-files", "-z", "--", "src"],
        )
        .decode("utf-8")
        .split("\0")
    )
    # The protected Store entry uses its own source-based freeze recipe.
    expected = {
        name.removeprefix("src/"): root / name
        for name in tracked
        if name and name != "src/store_main.py"
    }
    for notice in project["license-files"]:
        expected[dist + "licenses/" + notice] = root / notice
    generated = {
        dist + name
        for name in (
            "METADATA",
            "WHEEL",
            "RECORD",
            "entry_points.txt",
            "top_level.txt",
        )
    }
    with ZipFile(wheel) as archive:
        names = [entry.filename for entry in archive.infolist() if not entry.is_dir()]
        if len(names) != len(set(names)) or set(names) != set(expected) | generated:
            missing = sorted((set(expected) | generated) - set(names))
            extra = sorted(set(names) - (set(expected) | generated))
            raise ValueError(f"Wheel member mismatch: missing={missing}, extra={extra}")
        for name, path in expected.items():
            if archive.read(name) != path.read_bytes():
                raise ValueError(f"Wheel member differs from tracked source: {name}")
    return len(expected)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    print(f"Verified {check_wheel(root, args.wheel)} standalone wheel source/notice members.")


if __name__ == "__main__":
    main()
