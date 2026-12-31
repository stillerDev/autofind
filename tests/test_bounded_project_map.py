import json
import os
import re

import pytest

from core.config import IndexConfig
from core.mcp import McpServer, _looks_like_entry
from core.store import Store


@pytest.mark.parametrize("depth", [1, 2, 3])
@pytest.mark.parametrize("brief", [False, True])
def test_project_map_matches_legacy_sort_and_count_on_real_store(tmp_path, depth, brief):
    root = str(tmp_path / "project_%")
    db = tmp_path / "index.db"
    with Store(db, ram_bm25=False) as writer:
        dirs = [root, root + os.sep + "outside-looking"]
        dirs.extend(root + os.sep + f"module{i % 9}" + os.sep + f"leaf{i:02d}" for i in range(24))
        dirs.append(root + "sibling" + os.sep + "excluded")
        writer.conn.executemany("INSERT INTO dirs(path) VALUES(?)", ((path,) for path in dirs))
        for i in range(len(dirs)):
            names = ("readme.md", "README.MD", "main.py", "app.py", "index.js", "index.ts",
                     "package.json", "pyproject.toml", "Cargo.toml", "Makefile", "random.txt") if i == 0 else ("a.py", "b.txt", "c.png")
            writer.conn.executemany(
                "INSERT INTO file_rows(dir_id,name,size,mtime,sha256,kind,indexed_at) VALUES(?,?,?,?,?,?,?)",
                ((i + 1, name, 1111 * (j + i), i, b"", ("code", "text", "image")[(j + i) % 3], 0)
                 for j, name in enumerate(names)),
            )
        writer.conn.commit()
    server = McpServer(db, IndexConfig(home=tmp_path / "home"))
    server._store = Store(db, readonly=True, ram_bm25=False)
    try:
        conn = server._store.conn
        prefix = root + os.sep
        raw = conn.execute(
            "SELECT d.path AS dir, f.kind AS kind, COUNT(*) AS n, SUM(f.size) AS bytes "
            "FROM files f JOIN dirs d ON d.dir_id = f.dir_id WHERE d.path = ? COLLATE NOCASE "
            "OR substr(d.path, 1, ?) = ? COLLATE NOCASE GROUP BY d.dir_id, f.kind",
            (root, len(prefix), prefix),
        ).fetchall()
        buckets = {}
        for row in raw:
            parts = [part for part in re.split(r"[\\/]", str(row["dir"])[len(root):].strip("\\/")) if part]
            key = "\\".join(parts[:depth]) if parts else "."
            bucket = buckets.setdefault(key, {"path": key, "files": 0, "bytes": 0, "kinds": {}})
            bucket["files"] += int(row["n"])
            bucket["bytes"] += int(row["bytes"] or 0)
            bucket["kinds"][row["kind"]] = bucket["kinds"].get(row["kind"], 0) + int(row["n"])
        ordered = [{"path": b["path"], "files": b["files"], "kb": int(b["bytes"] / 1024),
                    "kinds": [k for k, _ in sorted(b["kinds"].items(), key=lambda x: -x[1])[:3]]}
                   for b in sorted(buckets.values(), key=lambda b: (-b["files"], b["path"]))]
        entries = conn.execute("SELECT name, kind, size FROM files WHERE dir_id = (SELECT dir_id FROM dirs WHERE path = ?)", (root,)).fetchall()
        expected_entries = [{"name": row["name"], "kb": int((row["size"] or 0) / 1024)}
                            for row in entries if _looks_like_entry(str(row["name"]))][:8]
        payload = json.loads(server._project_map({"path": root, "depth": depth, "brief": brief, "max_entries": 5})["content"][0]["text"])
        keep = 3 if brief else 5
        assert payload["dirs"] == ordered[:keep]
        assert payload["truncated"] == (len(ordered) > keep)
        if brief:
            assert payload["entities"] == []
        else:
            assert payload["entry_points"] == expected_entries
        empty = json.loads(server._project_map({"path": root + "-missing"})["content"][0]["text"])
        assert empty["dirs"] == [] and not empty["truncated"] and empty["entry_points"] == []
    finally:
        server.close()
