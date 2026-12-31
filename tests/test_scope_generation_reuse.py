"""Name-index generation reuse must not bypass file replacement or seal invalidation."""

from unittest.mock import patch

from core import nameindex
from core.embed import HashingEmbedder
from core.store import Store


def test_history_commits_keep_verified_generation(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "1")
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")  # legacy fingerprint path
    # Simulate rapid Windows WAL writes with indistinguishable mtimes.
    monkeypatch.setattr(nameindex, "_stamps", lambda _path: (0, 0))
    embedder = HashingEmbedder()
    db_path = tmp_path / "index.db"
    with Store(db_path, embedder.name, embedder.dim) as writer:
        for i in range(600):
            writer.upsert_file(str(tmp_path / "folder" / f"{i}.txt"), 1, 1, str(i), "text")
        writer.commit()
        with Store(db_path, embedder.name, embedder.dim, readonly=True) as reader:
            index = nameindex.load(reader)
            before = index.scope_positions([str(tmp_path / "folder").lower()]).tolist()
            assert len(before) == 600
            assert index._scope_order is not None
            assert nameindex.NAME_CACHE._verified_fp is not None
            old_key = nameindex.NAME_CACHE._key
            writer.save_search_query("normal history query")
            writer.commit()
            assert nameindex._stamps(db_path) == old_key[1]
            with patch.object(
                nameindex, "_build", side_effect=AssertionError("unnecessary rebuild")
            ):
                assert nameindex.load(reader) is index
                assert index.scope_positions([str(tmp_path / "folder").lower()]).tolist() == before
            assert nameindex.NAME_CACHE._key != old_key
            writer.relocate_stale("0", str(tmp_path / "new" / "0.txt"))
            writer.commit()
            new_index = nameindex.load(reader)
            assert new_index is not index
            assert len(new_index.scope_positions([str(tmp_path / "folder").lower()])) == 599
            assert len(new_index.scope_positions([str(tmp_path / "new").lower()])) == 1
    nameindex.NAME_CACHE.clear()


def test_different_file_identity_forces_loader(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "1")
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")  # legacy fingerprint path
    embedder = HashingEmbedder()
    db_path = tmp_path / "index.db"
    with Store(db_path, embedder.name, embedder.dim) as store:
        store.upsert_file(str(tmp_path / "doc.txt"), 1, 1, "digest", "text")
        store.commit()
        index = nameindex.load(store)
        identity = nameindex._file_identity(db_path)
        assert identity is not None
        with (
            patch.object(nameindex, "_file_identity", return_value=(identity[0], identity[1] + 1)),
            patch.object(nameindex, "_build", wraps=nameindex._build) as loader,
        ):
            assert nameindex.load(store) is not index
            loader.assert_called_once()
    nameindex.NAME_CACHE.clear()


def test_external_seal_flag_blocks_reuse_and_sidecar_read(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "1")
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")  # legacy fingerprint path
    embedder = HashingEmbedder()
    db_path = tmp_path / "index.db"
    with Store(db_path, embedder.name, embedder.dim) as writer:
        writer.upsert_file(str(tmp_path / "doc.txt"), 1, 1, "digest", "text")
        writer.commit()
        with Store(db_path, embedder.name, embedder.dim, readonly=True) as reader:
            index = nameindex.load(reader)
            assert nameindex.NAME_CACHE._verified_fp is not None
            writer.set_meta("sealed", "1")
            writer.commit()
            with patch.object(
                nameindex, "_load_sidecar", side_effect=AssertionError("sealed sidecar read")
            ):
                assert nameindex.load(reader) is not index
            assert nameindex.NAME_CACHE._verified_fp is None
    nameindex.NAME_CACHE.clear()


def test_clear_during_loader_is_not_overwritten(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "1")
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")  # legacy fingerprint path
    embedder = HashingEmbedder()
    db_path = tmp_path / "index.db"
    with Store(db_path, embedder.name, embedder.dim) as store:
        cache = nameindex._NameCache()

        def load_then_clear():
            index = nameindex._build(store)
            cache.clear()
            return index

        cache.get(store, load_then_clear)
        assert cache._index is None
        assert cache._verified_fp is None
