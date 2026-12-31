"""A calendar lower bound must narrow the explicit search time window."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from core import api
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.query import understand
from core.store import Store


def test_calendar_date_intersects_query_and_alias_time_window(tmp_path):
    emb = HashingEmbedder()
    config = IndexConfig(home=tmp_path / "home")
    db = tmp_path / "index.db"
    today = date.today()
    writer = Store(db, emb.name, emb.dim)
    try:
        for name, days_ago in (("recent.txt", 1), ("middle.txt", 10), ("older.txt", 60)):
            when = datetime.combine(today - timedelta(days=days_ago), datetime.min.time()).timestamp()
            writer.record_name_only(str(tmp_path / name), 1, when, "", "text")
        writer.set_alias("oldfiles", "modified:>30d")
        exact_day = (today - timedelta(days=10)).isoformat()
        writer.save_search("modified:" + exact_day, "fixed day")
        writer.commit()
    finally:
        writer.close()

    handler = object.__new__(api.Handler)
    handler.config = config
    handler._store = lambda: Store(db, emb.name, emb.dim, readonly=True)
    pool = SimpleNamespace(acquire=lambda create: create(), release=lambda store: store.close())
    since = (today - timedelta(days=20)).isoformat()

    def hits(q, calendar=None):
        params = {"q": [q], "limit": ["20"]}
        if calendar:
            params["since"] = [calendar]
        result = handler._run_search(params, visual=False)
        return sorted(hit.name for hit in result["page"].hits)

    with patch.object(api, "STATE", SimpleNamespace(read_stores=pool)), \
            patch.object(api, "get_embedder",return_value=emb), \
            patch.object(api, "_response_cache_stamp",return_value=None):
        assert hits("modified:>30d") == ["older.txt"]
        assert hits("ext:txt",since) == ["middle.txt", "recent.txt"]
        assert hits("modified:>30d",since) == []
        assert hits("oldfiles",since) == []
        assert hits("modified:<7d",since) == ["recent.txt"]
        assert hits("modified:>30d",(today - timedelta(days=90)).isoformat()) == ["older.txt"]
        assert hits("modified:>="+exact_day) == ["middle.txt", "recent.txt"]
        assert hits("modified:<"+exact_day) == ["older.txt"]
        reader = handler._store()
        try:
            saved = reader.saved_searches()[0]["query"]
        finally:
            reader.close()
        for advance in (0,30):
            fixed_now = datetime.combine(today+timedelta(days=advance),datetime.min.time()).timestamp()
            with patch.object(api,"understand",side_effect=lambda text, now=fixed_now: understand(text,now)):
                assert hits(saved) == ["middle.txt"]
