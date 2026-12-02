"""Fast first run: make the index useful in under two minutes.

The plan (local-reports/STRATEGY_BEAT_EVERYONE.md 0.5) is a two-tier root
plan: foreground roots are the folders a person actually looks in, indexed
first so the first query has real answers; everything else follows in the
background while the app is idle. A user who quits before the background pass
still keeps a working index of the folders they care about.
"""

from __future__ import annotations

import os
from pathlib import Path

FIRST_RESULTS_BUDGET_SECONDS = 120

FOREGROUND_NAMES = ("Documents", "Desktop", "Downloads")
FOREGROUND_NAMES_RU = ("Документы", "Рабочий стол", "Загрузки")


def quick_roots_plan(home: str | Path) -> dict[str, list[str]]:
    """Split a user profile into first-pass roots and a background remainder.

    Windows redirects these folders (OneDrive, localized names), so look at
    both the English and Russian names and keep whatever actually exists. The
    returned paths are plain strings: the caller passes them to the scanner.
    """
    home = Path(home)
    foreground: list[str] = []
    for name in FOREGROUND_NAMES + FOREGROUND_NAMES_RU:
        candidate = home / name
        if candidate.is_dir():
            foreground.append(str(candidate))
    onedrive = os.environ.get("OneDrive")
    if onedrive:
        for name in FOREGROUND_NAMES + FOREGROUND_NAMES_RU:
            candidate = Path(onedrive) / name
            if candidate.is_dir() and str(candidate) not in foreground:
                foreground.append(str(candidate))
    if not foreground:
        foreground = [str(home)]
    background = [str(home)]
    return {
        "foreground": foreground,
        "background": [root for root in background if root not in foreground],
    }
