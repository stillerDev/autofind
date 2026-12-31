"""Negated quoted content must be exact complement of positive content."""

from unittest.mock import patch

from core import nameindex
from core.embed import HashingEmbedder
from core.query import parse
from core.search import search_page
from core.store import Store


def test_parse_negated_content_phrase_preserves_quote():
    q = parse('-content:"red apple" -content:peach')
    assert q.not_content_phrases == ["red apple"]
    assert q.not_contents == ["peach"]
    assert q.has_filters and not q.is_empty
    assert q.chips[0].raw == '-content:"red apple"'


def test_negated_quoted_content_matches_prefix_order_in_all_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_RAM_FILTER", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as writer:
        byname = {
            "alpha.txt": "red apple",
            "beta.txt": "RED enormous apples",
            "gamma.txt": "red\napple",
            "delta.txt": "apple red",
            "plain.txt": "ordinary content",
            "unicode.txt": "Привет огромный мир",
            "special.txt": "other content peach",
        }
        for i, (name, body) in enumerate(byname.items()):
            fid = writer.upsert_file(str(tmp_path / name), 100, i, str(i), "text")
            writer.replace_chunks(fid, body)
        writer.commit()
    with Store(db, e.name, e.dim, readonly=True) as reader:

        def names(q, **kwargs):
            return {h.name for h in search_page(reader, e, q, limit=50, group=False, **kwargs).hits}

        # The packed substring-only engine must not handle phrase exclusions.
        with patch.object(
            reader, "packed_negative_mask", side_effect=AssertionError("phrase packed")
        ):
            for sort in ("name", "newest", "oldest"):
                assert names('-content:"red apple"', sort=sort) == {
                    "delta.txt",
                    "plain.txt",
                    "unicode.txt",
                    "special.txt",
                }
                assert names('-content:"red apple" -content:peach', sort=sort) == {
                    "delta.txt",
                    "plain.txt",
                    "unicode.txt",
                }
                assert "unicode.txt" not in names('-content:"привет мир"', sort=sort)
                assert not names('content:"red apple" -content:"red apple"', sort=sort)
            assert not names('content:"red apple" -content:"red apple" mode:exhaustive')
        # Bare content exclusion keeps literal substring behavior.
        assert names("-content:peach", sort="name") == set(byname) - {"special.txt"}
    nameindex.NAME_CACHE.clear()
