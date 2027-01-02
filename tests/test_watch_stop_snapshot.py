"""Stopping a read-only watcher scan must not run a later prune."""
import os
import threading

from core import watch
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


def test_stop_inside_startup_snapshot_preserves_rows_and_restart(tmp_path, monkeypatch):
    root = tmp_path / "corpus"
    root.mkdir()
    for i in range(24):
        (root / f"empty-{i:02}").mkdir()
    cfg = IndexConfig(home=tmp_path / "home", ocr_enabled=False, extract_workers=1)
    cfg.ensure_home()
    embed = HashingEmbedder()
    gone = str(root / "previously-indexed.txt")
    with Store(cfg.db_path, embed.name, embed.dim) as store:
        fid = store.upsert_file(gone, 42, 1.0, "aa" * 32, "text")
        store.set_note(fid, "keep until a complete scan confirms deletion")
        store.set_pin(fid, True)
        store.commit()

    entered, release, completed_prune = threading.Event(), threading.Event(), threading.Event()
    visits = 0
    scandir = os.scandir

    def blocking_scandir(path):
        nonlocal visits
        if isinstance(path, str) and os.path.dirname(path) == str(root):
            visits += 1
            if not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("test did not release scan")
        return scandir(path)

    monkeypatch.setattr(watch, "get_embedder", lambda *_: embed)
    monkeypatch.setattr(watch, "get_visual_embedder", lambda *_: None)
    monkeypatch.setattr(watch, "make_event_fan", lambda *_: None)
    monkeypatch.setattr(os, "scandir", blocking_scandir)
    watcher = watch.Watcher(
        [root], cfg, cfg.db_path, interval=.01, settle=0,
        on_batch=lambda *_: completed_prune.set(),
    )
    watcher.start()
    try:
        assert entered.wait(5)
        assert not watcher.stop(timeout=0)  # active scan still inside one syscall
        release.set()
        assert watcher.stop(timeout=5)
        with Store(cfg.db_path, embed.name, embed.dim) as store:
            row = store.get_file(gone)
            observed = (
                visits, watcher.state.removed, completed_prune.is_set(),
                row["id"] if row is not None else None,
                store.notes_for([fid]), fid in store.pinned_ids(),
            )
        assert observed == (
            1, 0, False, fid, {fid: "keep until a complete scan confirms deletion"}, True,
        )
        assert watcher.state.last_error is None

        # A normal restart still finishes its existing startup scan and
        # prunes the actually missing row. No change to snapshot semantics.
        watcher.start()
        assert completed_prune.wait(5)
        assert watcher.stop(timeout=5)
        assert visits == 25
        assert watcher.state.removed == 1 and watcher.state.last_error is None
        with Store(cfg.db_path, embed.name, embed.dim) as store:
            assert store.get_file(gone) is None
    finally:
        release.set()
        watcher.stop(timeout=5)
