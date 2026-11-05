"""Find a local SUMO installation without requiring third-party packages."""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def _is_sumo_home(path: Path) -> bool:
    return (path / "bin" / "sumo.exe").is_file() or (path / "bin" / "sumo").is_file()


def _candidates() -> list[Path]:
    found: list[Path] = []

    configured = os.environ.get("SUMO_HOME")
    if configured:
        found.append(Path(configured).expanduser())

    on_path = shutil.which("sumo") or shutil.which("sumo.exe")
    if on_path:
        found.append(Path(on_path).resolve().parent.parent)

    roots = [
        Path(r"C:\Program Files (x86)\SUMO"),
        Path(r"C:\Program Files\SUMO"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "SUMO",
        Path(r"D:\sumo"),
    ]
    for root in roots:
        if not root.is_dir():
            continue
        found.append(root)
        found.extend(
            child
            for child in root.iterdir()
            if child.is_dir() and child.name.lower().startswith("sumo-win")
        )
    return found


def find_sumo_home() -> Path | None:
    seen: set[str] = set()
    for candidate in _candidates():
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        key = str(resolved).lower()
        if key in seen:
            continue
        seen.add(key)
        if _is_sumo_home(resolved):
            return resolved
    return None


if __name__ == "__main__":
    home = find_sumo_home()
    if home:
        print(home)
