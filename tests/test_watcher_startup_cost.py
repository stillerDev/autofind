"""Watcher startup should not repeat scans or materialize the entire index."""
from unittest.mock import Mock, patch

from core.config import IndexConfig
from core.embed.hashing import HashingEmbedder
from core.store import Store
from core.watch import Watcher


def test_event_start_reuses_armed_snapshot(tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    cfg = IndexConfig(home=tmp_path / "home")
    (root / "note.txt").write_text("ordinary text " * 20, encoding="utf-8")
    watcher = Watcher([root], cfg, cfg.db_path, settle=0)
    fan = Mock()
    fan.broken = True
    fan.drain.return_value = []
    embedder = HashingEmbedder()
    with (
        patch("core.watch.make_event_fan", return_value=fan),
        patch("core.watch.get_embedder", return_value=embedder),
        patch("core.watch.get_visual_embedder", return_value=None),
        patch.object(watcher, "_snapshot", wraps=watcher._snapshot) as snapshot,
        patch.object(watcher, "_run_polling") as polling,
    ):
        watcher.run()
    assert watcher.state.last_error is None
    assert snapshot.call_count == 1
    assert str(root / "note.txt") in polling.call_args.args[3]
    fan.stop.assert_called_once()


def test_startup_prune_pages_keep_existing_outside_and_failed_roots(tmp_path):
    root = tmp_path / "watch"
    root.mkdir()
    offline = root / "offline"
    other = tmp_path / "unwatched"
    other.mkdir()
    cfg = IndexConfig(home=tmp_path / "home")
    embedder = HashingEmbedder()
    store = Store(cfg.db_path, embedder.name, embedder.dim)
    known = root / "known.txt"
    existing = root / "existing.txt"
    existing.write_text("exists", encoding="utf-8")
    paths = [
        root / "missing-1.txt", other / "not-watched.txt", known,
        root / "missing-2.txt", offline / "preserve.txt", existing,
        root / "missing-3.txt",
    ]
    try:
        for i, path in enumerate(paths, 1):
            store.upsert_file(str(path), 8, 1.0, f"{i:064x}", "text")
        store.commit()
        watcher = Watcher([root], cfg, cfg.db_path, settle=0)
        watcher._scan_errors = [(str(offline), "temporarily unavailable")]
        with patch("core.store_metadata.FILE_PATH_PAGE_SIZE", 2):
            assert watcher._drop_missing(store, {str(known): (8, 1.0)}) == 3
        assert {row["path"] for row in store.conn.execute("SELECT path FROM files")} == {
            str(other / "not-watched.txt"), str(known), str(offline / "preserve.txt"), str(existing)
        }
    finally:
        store.close()

def test_store_prune_pages_only_remove_missing_paths_in_scope(tmp_path):
    root, other = tmp_path / "watch", tmp_path / "watch-other"
    cfg = IndexConfig(home=tmp_path / "home")
    embedder = HashingEmbedder()
    store = Store(cfg.db_path, embedder.name, embedder.dim)
    keep = root / "keep.txt"
    outside = other / "keep.txt"
    try:
        paths = [root / "gone1.txt", outside, keep, root / "gone2.txt", root / "gone3.txt"]
        for i, path in enumerate(paths, 1):
            ident = store.upsert_file(str(path), 8, 1.0, f"{i:064x}", "text")
            if path in (keep, outside):
                store.set_note(ident, "keep metadata")
        store.commit()
        with patch("core.store_metadata.FILE_PATH_PAGE_SIZE", 2):
            assert store.prune({str(keep)}, [root]) == 3
        assert {row["path"] for row in store.conn.execute("SELECT path FROM files")} == {
            str(keep), str(outside)
        }
        assert all(store.notes_for([store.get_file(str(p))["id"]]).get(store.get_file(str(p))["id"]) == "keep metadata"
                   for p in (keep, outside))
        assert store.prune(set(), []) == 0
    finally:
        store.close()
