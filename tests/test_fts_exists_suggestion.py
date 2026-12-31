"""Spellcheck needs an FTS existence check, not a ranked result."""
from unittest.mock import patch

from core import bm25
from core.embed import HashingEmbedder
from core.store import Store


def _legacy(store, text):
    changed = False
    out = []
    terms = bm25.TOKEN_RE.findall(text)
    for term in terms:
        if len(term) >= 4 and store.bm25(f'"{term}"', limit=1) == []:
            fixed = store._correct_term(term.lower())
            if fixed and fixed != term.lower():
                out.append(fixed)
                changed = True
                continue
        out.append(term)
    return " ".join(out) if changed else None


def test_fts_existence_matches_ranked_nonemptiness_and_suggestions(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as store:
        texts = ["invoice budget review", "invoice project account",
                 "\u043e\u0442\u0447\u0435\u0442 \u043e\u043f\u043b\u0430\u0442\u0430", "\u4f60\u597d\u4e16\u754c", "caf\u00e9 caf\u00e9"]
        for i, text in enumerate(texts):
            fid = store.upsert_file(str(tmp_path / f"doc{i}.txt"), len(text), i, f"h{i}", "text")
            store.replace_chunks(fid, text)
        store.commit()
        for match in ('"invoice"', '"INVOICE"', '"invoice"*', '"budggett"', '"missing"',
                      '"\u043e\u0442\u0447\u0435\u0442"', '"caf\u00e9"', '"cafe"', '"\u4f60\u597d"', '(', '"invoice" OR "project"'):
            assert store._has_fts_match(match) == bool(store.bm25(match, 1))
        for query in ("invoice budget", "budggett review", "invocie project", "missing",
                      "invoice invoice", "\u043e\u0442\u0447\u0435\u0442 \u043e\u043f\u043b\u0430\u0442\u0430", "caf\u00e9", "a", ""):
            expected = _legacy(store, query)
            with patch.object(Store, "bm25", side_effect=AssertionError("ranked existence probe")):
                assert store.did_you_mean(query) == expected

        # A newly queued FTS write must be visible to the existence probe just
        # as it was to the old ranked lookup.
        fid = store.upsert_file(str(tmp_path / "new.txt"), 12, 9, "new", "text")
        store.replace_chunks(fid, "newterm invoice")
        assert store._has_fts_match('"newterm"')
        assert store.did_you_mean("newterm") is None
