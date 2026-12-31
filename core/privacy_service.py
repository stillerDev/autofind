"""Read-only privacy reports for the local index."""

from __future__ import annotations


def privacy_report(open_store, enabled: bool, active_categories: frozenset[str]) -> dict:
    from .privacy import describe, indexed_sensitive

    store = open_store()
    try:
        found = indexed_sensitive(
            store, limit=50, categories=active_categories,
        )
    finally:
        store.close()
    description = describe()
    return {
        "enabled": enabled,
        "patterns": len(description["sensitive_dirs"]),
        "count": len(found),
        "files": found,
        "categories": [
            {"id": item["id"], "enabled": item["id"] in active_categories}
            for item in description["categories"]
        ],
    }


def categories_report(enabled: bool, active_categories: frozenset[str]) -> dict:
    from .privacy import describe

    catalog = describe()["categories"]
    return {
        "enabled": enabled,
        "available": [item["id"] for item in catalog],
        "categories": [
            {"id": item["id"], "enabled": item["id"] in active_categories}
            for item in catalog
        ],
    }


def purge(open_store, active_categories: frozenset[str]) -> dict:
    """Remove files already indexed before the privacy filter was enabled."""
    from .privacy import purge_indexed

    store = open_store()
    try:
        return purge_indexed(store, categories=active_categories)
    finally:
        store.close()


def update_privacy(config, enabled_value, categories_value) -> None:
    """Apply the permissive legacy settings route and persist its result."""
    from .config import save_privacy_prefs
    from .privacy import describe

    if isinstance(enabled_value, bool):
        config.privacy = enabled_value
    if isinstance(categories_value, list):
        known = {item["id"] for item in describe()["categories"]}
        config.privacy_categories = frozenset(
            name for name in (str(item) for item in categories_value)
            if name in known
        )
    save_privacy_prefs(config)


def update_categories(config, enabled_value, categories: list) -> list[str]:
    """Apply the strict categories route, returning its unknown IDs if any."""
    from .config import save_privacy_prefs
    from .privacy import describe

    known = {item["id"] for item in describe()["categories"]}
    unknown = sorted({str(item) for item in categories if str(item) not in known})
    if unknown:
        return unknown
    if isinstance(enabled_value, bool):
        config.privacy = enabled_value
    config.privacy_categories = frozenset(str(item) for item in categories)
    save_privacy_prefs(config)
    return []
