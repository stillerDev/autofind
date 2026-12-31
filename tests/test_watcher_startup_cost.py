"""Watcher startup should not repeat scans or materialize the entire index."""
import threading
from unittest.mock import Mock, patch

from core.config import IndexConfig
from core.embed.hashing import HashingEmbedder
from core.store import Store
from core.watch import EventFan, Watcher


def test_event_start_reuses_armed_snapshot(tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    cfg = IndexConfig(home=tmp_path / "home")
    (root / "note.txt").write_text("ordinary text " * 20, encoding="utf-8")
    watcher = Watcher([root], cfg, cfg.db_path, settle=0)
    fan = Mock()
    fan.broken = True
    fan.drain.return_value = []
    fan.take_overflow.return_value = False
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

def test_event_buffer_overflow_is_bounded_and_acknowledged(tmp_path):
    fan = EventFan.__new__(EventFan)
    fan._lock = threading.Lock()
    fan._events = set()
    fan._overflow = threading.Event()
    with patch("core.watch.MAX_PENDING_EVENTS", 2):
        fan._push(str(tmp_path), "a.txt")
        fan._push(str(tmp_path), "b.txt")
        fan._push(str(tmp_path), "a.txt")  # duplicate doesn't overflow
        assert not fan.take_overflow()
        fan._push(str(tmp_path), "c.txt")
    assert fan.drain() == [str(tmp_path / "c.txt")]
    assert fan.take_overflow()
    assert not fan.take_overflow()


def test_overflow_resyncs_after_settle_not_minute(tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    cfg = IndexConfig(home=tmp_path / "home")
    watcher = Watcher([root], cfg, cfg.db_path, interval=2, settle=0.25)
    previous = {str(root / "old.txt"): (10, 0)}
    current = {str(root / "new.txt"): (20, 1)}
    fan = Mock()
    fan.broken = False
    fan.drain.return_value = []
    fan.take_overflow.side_effect = [True, False]
    watcher._stop = Mock()
    watcher._stop.wait.side_effect = [False, False, True]
    with (
        patch("core.watch.time.time", side_effect=[1000.0, 1000.2, 1000.6]),
        patch.object(watcher, "_snapshot", return_value=current) as scan,
        patch.object(watcher, "_apply") as apply,
    ):
        watcher._run_events(None, None, None, fan, previous)
    scan.assert_called_once_with(previous)
    apply.assert_called_once_with(None, None, None, [str(root / "new.txt")], [str(root / "old.txt")])
