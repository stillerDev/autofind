"""Display and exports retain legal old file timestamps on Windows."""
import csv
import io
import json
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.api import Handler
from core.cli import _cmd_export
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


def test_csv_export_keeps_pre_epoch_file(tmp_path):
    db = tmp_path / "index.db"
    embedder = HashingEmbedder()
    with Store(db, embedder.name, embedder.dim) as store:
        file_id = store.upsert_file(str(tmp_path / "archive.txt"), 12, -86400.0, "x" * 64, "text")
        store.replace_chunks(file_id, ["archive ledger"], None)
    out = tmp_path / "out.csv"
    # Windows localtime rejects negative timestamps. Emulate this on POSIX too.
    localtime = time.localtime

    def windows_localtime(value=None):
        if value is not None and value < 0:
            raise OSError("timestamp outside localtime range")
        return localtime(value)

    with patch("time.localtime", windows_localtime):
        args = SimpleNamespace(query="archive", format="csv", limit=10, out=out)
        assert _cmd_export(args, IndexConfig(home=tmp_path), db) == 0
    rows = list(csv.DictReader(io.StringIO(out.read_text(encoding="utf-8-sig"))))
    assert rows[0]["name"] == "archive.txt"
    assert rows[0]["modified"] == "1969-12-31 00:00 UTC"


def test_api_csv_export_keeps_pre_epoch_file():
    hit = SimpleNamespace(name="archive.txt", path="fixture/archive.txt", kind="text", size=12,
                          mtime=-86400.0, score=1.0, opens=0, file_id=1)
    output = io.BytesIO()
    handler = SimpleNamespace(
        _run_search=lambda *args, **kwargs: {"page": SimpleNamespace(hits=[hit]), "tags": {}},
        send_response=lambda *args: None, send_header=lambda *args: None,
        end_headers=lambda: None, wfile=output,
    )
    with patch("time.localtime", side_effect=OSError("unsupported old timestamp")):
        Handler._export(handler, {})
    rows = list(csv.DictReader(io.StringIO(output.getvalue().decode("utf-8-sig"))))
    assert rows[0]["modified"] == "1969-12-31 00:00 UTC"

def test_modern_timestamp_retains_existing_local_format():
    from core.search_output import format_file_date

    value = 1700000000.0
    assert format_file_date(value) == time.strftime("%Y-%m-%d %H:%M", time.localtime(value))
    assert format_file_date(value, date_only=True) == time.strftime("%Y-%m-%d", time.localtime(value))

@pytest.mark.parametrize("tool", ["search", "read_snippet"])
def test_mcp_search_and_snippet_keep_old_file_date(tmp_path, tool):
    from core.mcp import McpServer

    db = tmp_path / "index.db"
    path = str(tmp_path / "archive.txt")
    embedder = HashingEmbedder()
    with Store(db, embedder.name, embedder.dim) as store:
        file_id = store.upsert_file(path, 12, -86400.0, "x" * 64, "text")
        store.replace_chunks(file_id, ["archive ledger"], None)
    server = McpServer(db, IndexConfig(home=tmp_path))
    localtime = time.localtime

    def windows_localtime(value=None):
        if value is not None and value < 0:
            raise OSError("timestamp outside localtime range")
        return localtime(value)

    def call(name, arguments):
        result = server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })["result"]
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    try:
        with patch("time.localtime", windows_localtime):
            if tool == "search":
                assert call("search", {"query": "archive"})["hits"][0]["modified"] == "1969-12-31 UTC"
            else:
                assert call("read_snippet", {"path": path})["modified"] == "1969-12-31 00:00 UTC"
    finally:
        server.close()

@pytest.mark.parametrize("with_file", [True, False])
def test_mcp_date_span_distinguishes_epoch_from_no_dates(tmp_path, with_file):
    from core.mcp import McpServer

    db = tmp_path / "index.db"
    embedder = HashingEmbedder()
    with Store(db, embedder.name, embedder.dim) as store:
        if with_file:
            store.upsert_file(str(tmp_path / "epoch.txt"), 12, 0.0, "x" * 64, "text")
    server = McpServer(db, IndexConfig(home=tmp_path))

    def call(name):
        result = server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": {}},
        })["result"]
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    try:
        index = call("index_state")
        guide = call("guide")
        expected_day = time.strftime("%Y-%m-%d", time.localtime(0)) if with_file else None
        expected_time = time.strftime("%Y-%m-%d %H:%M", time.localtime(0)) if with_file else None
        assert guide["span"] == [expected_day, expected_day]
        assert index["newest_file"] == expected_time
        if with_file:
            assert isinstance(index["index_age_seconds"], int)
        else:
            assert index["index_age_seconds"] is None
    finally:
        server.close()
