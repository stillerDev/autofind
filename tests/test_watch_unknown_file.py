"""Transient filesystem read errors must not evict indexed personal metadata."""
from pathlib import Path

import pytest

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store
from core.watch import Watcher


@pytest.mark.parametrize("phase", ["event", "startup", "poll"])
def test_watcher_does_not_treat_unreadable_as_deleted(tmp_path, monkeypatch, phase):
    root = tmp_path / "corpus"
    root.mkdir()
    cfg = IndexConfig(home=tmp_path / "home", ocr_enabled=False, extract_workers=1)
    cfg.ensure_home()
    embed = HashingEmbedder()
    keep, gone = root / "busy.txt", root / "deleted.txt"
    keep.write_text("A synthetic document unavailable for a single watcher probe.")
    watcher = Watcher([root], cfg, cfg.db_path, settle=0)
    with Store(cfg.db_path, embed.name, embed.dim) as store:
        fid = store.upsert_file(str(keep), 33, 1.0, "aa" * 32, "text")
        store.set_note(fid, "keep my note")
        store.set_pin(fid, True)
        store.upsert_file(str(gone), 33, 1.0, "bb" * 32, "text")
        store.commit()

        # Windows/pathlib can raise a sharing/permission error or suppress it
        # and return False from a predicate. Model both views of the same error.
        stat, is_file, exists = Path.stat, Path.is_file, Path.exists

        def intermittent_stat(path, *args, **kwargs):
            if path == keep:
                raise PermissionError("synthetic busy file")
            return stat(path, *args, **kwargs)

        with monkeypatch.context() as fs:
            fs.setattr(Path, "stat", intermittent_stat)
            fs.setattr(Path, "exists", lambda p: False if p == keep else exists(p))
            fs.setattr(Path, "is_file", lambda p: False if p == keep else is_file(p))
            if phase == "event":
                watcher._apply_events(store, embed, None, [str(keep), str(gone)])
            elif phase == "startup":
                watcher._drop_missing(store, {})
            else:
                previous = dict.fromkeys((str(keep), str(gone)), (33, 1.0))
                fs.setattr("core.watch.scan_entries", lambda *_, **_kwargs: ([root], iter(())))
                changed, removed = watcher._diff(previous, watcher._snapshot(previous))
                watcher._apply(store, embed, None, changed, removed)

    with Store(cfg.db_path, embed.name, embed.dim) as store:
        assert store.get_file(str(gone)) is None
        row = store.get_file(str(keep))
        assert row is not None and row["id"] == fid
        assert store.notes_for([fid]) == {fid: "keep my note"}
        assert fid in store.pinned_ids()
        watcher._apply_events(store, embed, None, [str(keep)])
        assert store.get_file(str(keep))["id"] == fid
