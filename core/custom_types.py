"""User-defined file-type tabs.

A custom type is a name plus a set of filename masks (`*.jpg`). It lives in
`~/.autofind/types.json` next to the index, never inside a scanned tree: the
catalog is the user's own data, and rebuilding the index must not forget it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile

TYPES_FILE = "types.json"
MAX_TYPES = 50
MAX_MASKS = 32
MAX_NAME = 40

_ID = re.compile(r"^[a-z0-9_-]{1,32}$")
_SLUG = re.compile(r"[^a-z0-9_-]+")


@dataclass(slots=True)
class CustomType:
    id: str
    name: str
    masks: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "masks": list(self.masks)}


def slugify(name: str) -> str:
    slug = _SLUG.sub("-", name.strip().lower()).strip("-_")
    return slug[:32] or "type"


def normalise_mask(raw: str) -> str | None:
    """Turn `jpg`, `.JPG` or `C:\\pics\\*.png` into a lowercase basename glob."""
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return None
    text = text.rsplit("/", 1)[-1].strip().lower()
    if not text or not any(char.isalnum() for char in text):
        return None
    if not any(char in text for char in "*?["):
        if "." in text:
            text = "*" + text[text.index("."):]
        else:
            text = "*." + text
    if text in {"*", "*.*", "*?", "?*", "."}:
        return None
    return text


def _unique(type_id: str, seen: set[str]) -> str:
    if type_id not in seen:
        return type_id
    number = 2
    while True:
        suffix = f"-{number}"
        candidate = type_id[:32 - len(suffix)] + suffix
        if candidate not in seen:
            return candidate
        number += 1


def coerce_types(rows) -> list[CustomType]:
    """Sanitise a request body or a file into the shape the rest of the app uses."""
    if not isinstance(rows, list):
        raise ValueError("types must be a list")
    out: list[CustomType] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()[:MAX_NAME]
        if not name:
            continue
        raw_id = str(row.get("id") or "").strip().lower()
        type_id = _unique(raw_id if _ID.match(raw_id) else slugify(name), seen)
        seen.add(type_id)
        masks: list[str] = []
        raw_masks = row.get("masks")
        for mask in raw_masks if isinstance(raw_masks, list) else []:
            normalised = normalise_mask(mask)
            if normalised and normalised not in masks:
                masks.append(normalised)
        out.append(CustomType(type_id, name, masks[:MAX_MASKS]))
        if len(out) >= MAX_TYPES:
            break
    return out


def read_types(home: Path, *, strict: bool = False) -> list[CustomType]:
    """The editor must distinguish a new catalog from an unreadable one."""
    try:
        data = json.loads((home / TYPES_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        if strict:
            raise
        return []
    rows = data.get("types") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        if strict:
            raise ValueError("invalid custom file type catalog")
        return []
    return coerce_types(rows)


def save_types(home: Path, types: list[CustomType]) -> None:
    """Replace the complete catalog atomically, or raise without losing it."""
    home.mkdir(parents=True, exist_ok=True)
    target = home / TYPES_FILE
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=home, prefix=target.name + ".",
            suffix=".part", delete=False,
        ) as staged:
            temporary = Path(staged.name)
            json.dump(
                {"version": 1, "types": [item.as_dict() for item in types]},
                staged, ensure_ascii=False, indent=2,
            )
        temporary.replace(target)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def find_type(types: list[CustomType], type_id: str) -> CustomType | None:
    for item in types:
        if item.id == type_id:
            return item
    return None
