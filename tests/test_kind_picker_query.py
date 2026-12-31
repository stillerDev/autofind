"""A single UI category chip narrows the explicit type filter."""
from types import SimpleNamespace
from unittest.mock import patch

from core import api
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


def test_kind_picker_intersects_explicit_type_and_alias(tmp_path):
    emb = HashingEmbedder()
    config = IndexConfig(home=tmp_path / "home")
    db = tmp_path / "index.db"
    writer = Store(db, emb.name, emb.dim)
    try:
        for name, kind in (("paper.pdf","pdf"),("photo.png","image"),("notes.txt","text")):
            writer.record_name_only(str(tmp_path / name), 1, 1, "", kind)
        writer.set_alias("onlyphotos", "type:image")
        writer.commit()
    finally:
        writer.close()

    handler = object.__new__(api.Handler)
    handler.config = config
    handler._store = lambda: Store(db, emb.name, emb.dim, readonly=True)
    pool = SimpleNamespace(acquire=lambda create: create(), release=lambda store: store.close())

    def hits(q, kind=""):
        params = {"q": [q], "kind": [kind], "limit": ["20"]}
        result = handler._run_search(params, visual=False)
        return sorted(hit.name for hit in result["page"].hits)

    with patch.object(api, "STATE", SimpleNamespace(read_stores=pool)), \
            patch.object(api, "get_embedder",return_value=emb), \
            patch.object(api, "_response_cache_stamp",return_value=None):
        # Multiple explicit types are alternatives within the query.
        assert hits("type:pdf type:image") == ["paper.pdf","photo.png"]
        assert hits("type:image","pdf") == []
        assert hits("onlyphotos","pdf") == []
        assert hits("type:pdf type:image","pdf") == ["paper.pdf"]
        assert hits("type:pdf","pdf") == ["paper.pdf"]
        assert hits("type:pdf","docs") == ["paper.pdf"]
        assert hits("ext:pdf","pdf") == ["paper.pdf"]
        assert hits("-type:pdf","pdf") == []
        assert hits("photo type:image") == ["photo.png"]
        assert hits("photo type:image","pdf") == []
