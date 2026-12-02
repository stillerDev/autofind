"""Listary's hook: launch apps and folders straight from the search box.

`run:chrome` is resolved against the applications the machine actually has
(Start Menu shortcuts on Windows, .desktop files on Linux, /Applications on
macOS). No registry of hard-coded app names — those rot the moment software is
installed in a non-default place.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

# Usage decays over 30 days: a file opened a year ago is not "recent" anymore.
USAGE_HALF_LIFE_SECONDS = 30 * 24 * 3600
MAX_USAGE_BOOST = 50.0
RECENT_WINDOW_SECONDS = 30 * 24 * 3600


def parse_run_query(query: str) -> str | None:
    """The app name after `run:`, or None when the query is not a launch."""
    lowered = query.strip().lower()
    if not lowered.startswith("run:"):
        return None
    return lowered[4:].strip() or None


def resolve_launch(query: str) -> dict:
    """Resolve `run:name` to an executable path when one is findable."""
    name = parse_run_query(query)
    if not name:
        return {"target": None, "path": None}
    needle = name.casefold()
    candidates: list[Path] = []
    if os.name == "nt":
        roots = [
            Path(os.environ.get("APPDATA") or "") / "Microsoft" / "Windows" /
            "Start Menu" / "Programs",
            Path(os.environ.get("ProgramData") or "C:/ProgramData") /
            "Microsoft" / "Windows" / "Start Menu" / "Programs",
        ]
        for root in roots:
            if root.is_dir():
                candidates.extend(root.rglob("*.lnk"))
    else:
        for root in (Path("/usr/share/applications"), Path.home() / ".local/share/applications"):
            if root.is_dir():
                candidates.extend(root.glob("*.desktop"))
    for candidate in candidates:
        if needle in candidate.stem.casefold():
            return {"target": name, "path": str(candidate)}
    return {"target": name, "path": None}


def usage_boost(opens: int, opened_at: float | None = None) -> float:
    """How much recent usage should lift a result, in score points."""
    if opens <= 0:
        return 0.0
    if opened_at is None:
        return min(MAX_USAGE_BOOST, 5.0 * opens)
    age = max(0.0, time.time() - opened_at)
    weight = 0.5 ** (age / USAGE_HALF_LIFE_SECONDS)
    return min(MAX_USAGE_BOOST, 5.0 * opens * weight)


def open_target(path: str) -> bool:
    """Open a resolved application/folder with the OS shell. Returns success."""
    try:
        if os.name == "nt":
            os.startfile(path)
        else:
            subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    except OSError:
        return False
    return True
