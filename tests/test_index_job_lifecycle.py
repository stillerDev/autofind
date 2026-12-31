from types import SimpleNamespace

from core import api, indexer
from core.config import IndexConfig


def test_index_elapsed_uses_monotonic_time(tmp_path, monkeypatch):
    class DeferredThread:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            pass

    wall = [100.0]
    mono = [100.0]
    monkeypatch.setattr(api.threading, "Thread", DeferredThread)
    monkeypatch.setattr(api.time, "time", lambda: wall[0])
    monkeypatch.setattr(api.time, "monotonic", lambda: mono[0])
    job = api.IndexJob()
    assert job.start([str(tmp_path)], IndexConfig(home=tmp_path), tmp_path / "fixture.db", False)
    wall[0] = 90.0
    mono[0] = 101.0
    assert job.snapshot()["elapsed"] == 1.0


def test_index_job_remains_running_until_finish_time_is_recorded(tmp_path, monkeypatch):
    job = api.IndexJob()
    job.running = True
    job.started_at = 10.0
    observations = []

    def final_time():
        observations.append(job.running)
        return 12.0

    monkeypatch.setattr(api.time, "time", final_time)
    monkeypatch.setattr(api.time, "monotonic", final_time)
    monkeypatch.setattr(api, "get_embedder", lambda *_: SimpleNamespace(name="fixture", dim=8))
    monkeypatch.setattr(api, "get_visual_embedder", lambda *_: None)
    monkeypatch.setattr(api, "Store", lambda *_: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(api.STATE, "log", SimpleNamespace(write=lambda *_args, **_kwargs: None))
    monkeypatch.setattr(api, "clear_search_cache", lambda: None)
    result = SimpleNamespace(seconds=2,indexed=1,skipped=0,pruned=0,as_dict=lambda:{"indexed":1})
    monkeypatch.setattr(indexer,"run_index",lambda *_args,**_kwargs:result)
    job._run([str(tmp_path)], IndexConfig(home=tmp_path), tmp_path / "fixture.db", False)
    # A new start is allowed only after the old generation's finish time is
    # published; the otherwise free slot could be reused by another request.
    assert observations == [True]
    assert job.snapshot()["elapsed"] == 2.0
    assert job.snapshot()["running"] is False
    assert job.snapshot()["result"] == {"indexed":1}
