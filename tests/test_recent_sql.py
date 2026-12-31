import random
import sqlite3
from fnmatch import fnmatchcase
from types import SimpleNamespace

from core import api, user_data_service
from core.embed import HashingEmbedder
from core.store import Store


def test_recent_compact_projection_preserves_canonical_order_and_metadata(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        ids = []
        for i in range(160):
            name = ("screenshot.PNG", "screen_shot.png", "photo.png",
                    "\u0441\u043d\u0438\u043c\u043e\u043a.png", "report.txt", "notes.md")[i % 6]
            kind = "image" if i % 6 < 4 else "text"
            path = str(tmp_path / f"folder{i % 9}" / str(i) / name)
            fid = w.upsert_file(path, 100 + i, i % 7, str(i), kind)
            ids.append(fid)
            w.conn.execute("UPDATE file_rows SET indexed_at=? WHERE id=?", (i % 11, fid))
            if i % 4 == 0:
                w.conn.execute("INSERT INTO usage(file_id,opens,last_open) VALUES(?,1,?)",
                               (fid, 0 if i % 8 == 0 else 100 + i % 3))
        w.commit()
        # A corrupt/orphan metadata row must never consume the top-K slot.
        w.conn.execute("PRAGMA foreign_keys=OFF")
        w.conn.execute(
            "INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at) "
            "VALUES (99999,99999,'screenshot.png',1,1,x'01','image',99999)"
        )
        w.commit()

        w.conn.create_function("af_is_screenshot", 1, lambda name: int(api._looks_like_screenshot(name or "")))
        for kind in ("", "text", "image", "screenshot", "unknown"):
            kinds = api.KIND_MAP.get(kind)
            params = list(kinds or ())
            where = ""
            if kinds:
                where = " WHERE f.kind IN (" + ",".join("?" * len(kinds)) + ")"
            elif kind == "screenshot":
                where = " WHERE f.kind='image' AND af_is_screenshot(f.name)"
            for ascending in (False, True):
                direction = "ASC" if ascending else "DESC"
                for limit in (1, 7, 60):
                    rows = w.conn.execute(
                        "SELECT f.id AS file_id, f.path, f.name, f.kind, f.size, f.mtime, "
                        "COALESCE(NULLIF(u.last_open,0), f.indexed_at,0) AS seen_at "
                        "FROM files f LEFT JOIN usage u ON u.file_id=f.id "
                        f"{where} ORDER BY seen_at {direction}, f.id {direction} LIMIT ?",
                        (*params, limit),
                    ).fetchall()
                    expected = []
                    for row in rows:
                        item = dict(row)
                        name = item["name"]
                        item["ext"] = name.rsplit(".", 1)[-1].lower()[:12] if "." in name else ""
                        item["thumb"] = str(row["file_id"]) if row["kind"] == "image" else None
                        expected.append(item)
                    actual = user_data_service.recent_files(
                        lambda: Store(db, e.name, e.dim, readonly=True, ram_bm25=False),
                        limit, kind, ascending, api.KIND_MAP, api._looks_like_screenshot, str,
                    )
                    assert actual == {"recent": expected}
                    assert 99999 not in {item["file_id"] for item in actual["recent"]}


def test_recent_legacy_table_fallback_is_read_only():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE files(id INTEGER PRIMARY KEY,path TEXT,name TEXT,kind TEXT,size INTEGER,"
        "mtime REAL,indexed_at REAL)"
    )
    conn.execute("CREATE TABLE usage(file_id INTEGER,last_open REAL)")
    conn.executemany("INSERT INTO files VALUES(?,?,?,?,?,?,?)", (
        (1, "C:/a.txt", "a.txt", "text", 20, 2, 1),
        (2, "C:/b.txt", "b.txt", "text", 30, 3, 5),
    ))
    conn.execute("INSERT INTO usage VALUES(1,10)")
    store = SimpleNamespace(conn=conn, close=conn.close)
    result = user_data_service.recent_files(
        lambda: store, 2, "", False, {}, lambda _: False, str,
    )
    assert [item["file_id"] for item in result["recent"]] == [1, 2]
    assert [item["seen_at"] for item in result["recent"]] == [10, 5]

def test_screenshot_substring_classifier_equals_original_globs():
    rng = random.Random(1901)
    names = [
        "SCREEN_SHOT.PNG", "ScreenShot.png", "snip.png", "\u0421\u041d\u0418\u041c\u041e\u041a.PNG", "\u0421\u043a\u0440\u0438\u043d.png",
        "photo.png", "a\nSNIP\nb.png", "screen-shot.jpg", "screen__shot.png", "",
    ]
    alphabet = "ab_ \u03a9\u0410\u0130\u212a\ud800\n."
    for _ in range(500):
        left = "".join(rng.choices(alphabet, k=rng.randrange(12)))
        right = "".join(rng.choices(alphabet, k=rng.randrange(12)))
        middle = rng.choice(("", "SCREEN SHOT", "screenshot", "snip", "\u0421\u041a\u0420\u0418\u041d", "\u0441\u043d\u0438\u043c\u043e\u043a"))
        names.append(left + middle + right)
    for name in names:
        expected = any(fnmatchcase(name.replace("_", " ").lower(), mask)
                       for mask in api.SCREENSHOT_MASKS)
        assert api._looks_like_screenshot(name) == expected
