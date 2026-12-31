"""Verbose CLI stats must retain suffix and tie-order semantics while streaming."""
from collections import Counter
from pathlib import Path

from core.cli import _cmd_stats
from core.config import IndexConfig
from core.store import Store


def test_verbose_stats_order_and_suffixes(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("AUTOFIND_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AUTOFIND_EMBEDDER", "hashing")
    db_path = tmp_path / "index.db"
    config = IndexConfig(home=tmp_path / "home")
    names = [
        ("Отчёт.PDF", "document"), ("photo.JpG", "image"),
        (".gitignore", "code"), ("archive.tar.GZ", "other"),
        ("résumé.pdf", "document"), ("capture.jpg", "image"),
        ("plain", "code"), ("trailing.", "other"),
        ("dir.name/file", "text"), ("data.数据", "text"),
    ]
    # More than 20 tied suffixes exercises stable truncation.
    names.extend((f"n{i:02d}.Ext{i:02d}", "other") for i in range(25))
    with Store(db_path, ram_bm25=False) as store:
        store.conn.execute("INSERT INTO dirs(path) VALUES('Synthetic')")
        store.conn.executemany(
            "INSERT INTO file_rows(dir_id,name,size,mtime,sha256,kind,indexed_at) "
            "VALUES(1,?,0,0,x'',?,0)", names,
        )
        store.commit()
        rows = store.conn.execute("SELECT kind, name FROM files").fetchall()
    kinds = Counter(str(row["kind"]) for row in rows)
    extensions = Counter(Path(row["name"]).suffix.lower() or "(none)" for row in rows)
    expected = ["kinds:", *(f"  {key:<16} {count}" for key, count in kinds.most_common()),
                "top extensions:", *(f"  {key:<16} {count}"
                                      for key, count in extensions.most_common(20))]
    assert _cmd_stats(config, db_path, verbose=True) == 0
    report = capsys.readouterr().out
    assert report.splitlines()[report.splitlines().index("kinds:"):] == expected
    assert _cmd_stats(config, db_path, verbose=False) == 0
    assert "kinds:" not in capsys.readouterr().out
    # Cursor and Store were released (Windows rejects rename of open DBs).
    db_path.rename(tmp_path / "renamed.db")
