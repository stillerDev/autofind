"""Duplicate document fingerprints may reuse only identical plaintext row snapshots."""

from unittest.mock import patch

from core import store as mod
from core import vault
from core.embed import HashingEmbedder
from core.store import Store


def test_duplicate_report_reuses_shared_text_only_within_scan(tmp_path, monkeypatch):
    e = HashingEmbedder()
    body = "quarterly invoice project accounts schedule review department finance " * 20
    different = "different application browser extension graphics rendering platform " * 20
    with Store(tmp_path / "test.db", e.name, e.dim, ram_bm25=False) as store:
        ids = []
        for i, text in enumerate([body] * 4 + ["tiny"] * 2 + [different]):
            fid = store.upsert_file(str(tmp_path / f"doc{i}.txt"), len(text), i, str(i), "text")
            store.replace_chunks(fid, [text], None)
            ids.append(fid)
        store.commit()
        original = mod._simhash
        monkeypatch.setenv("AUTOFIND_STREAM_DUPLICATE_DOCS", "0")
        events = []
        with patch.object(mod, "_simhash", wraps=original) as fingerprint:
            result = store.duplicate_documents(progress=lambda d, t: events.append((d, t)))
            assert fingerprint.call_count == 3  # Includes cached zero for tiny text.
        assert events[0] == (0, 7) and events[-1] == (7, 7)
        assert any(len(g["items"]) == 4 for g in result)

        monkeypatch.setenv("AUTOFIND_STREAM_DUPLICATE_DOCS", "1")
        stream_events = []
        with patch.object(mod, "_simhash", wraps=original) as fingerprint:
            streamed = store.duplicate_documents(progress=lambda d, t: stream_events.append((d, t)))
            assert fingerprint.call_count == 7  # Re-entrant callback path stays canonical.
        assert streamed == result
        assert stream_events == events
        with patch.object(mod, "_simhash", wraps=original) as fingerprint:
            assert store.duplicate_documents() == result
            assert fingerprint.call_count == 3

        # A following scan sees the new text; no state survives the call.
        store.replace_chunks(ids[0], [different], None)
        store.commit()
        changed = store.duplicate_documents()
        assert changed != result

        # Encrypted row reads must never bypass the vault or reuse fingerprints.
        monkeypatch.setenv("AUTOFIND_STREAM_DUPLICATE_DOCS", "0")
        try:
            vault.install(vault.Vault(b"k" * 32))
            store.seal_index()
            with patch.object(mod, "_simhash", wraps=original) as fingerprint:
                assert store.duplicate_documents() == changed
                assert fingerprint.call_count == 7
        finally:
            vault.install(None)
