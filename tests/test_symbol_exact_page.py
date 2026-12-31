from core.embed import HashingEmbedder
from core.store import Store


def test_indexed_exact_symbol_page_matches_canonical_full_ranking(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        ids = []
        for i in range(150):
            fid = w.upsert_file(str(tmp_path / f"dir{i % 5}" / f"module-{149-i:03d}.py"),
                                100, i, f"h{i}", "code")
            ids.append(fid)
            names = [
                "render" if i % 2 else "Render", "render_extra",
                "_render_legacy", "get_item", "getXitem", "\u0130", "i\u0307",
            ]
            if i % 9 == 0:
                names.append("rare")
            # Deliberate same-name, same-line tie checks stable legacy order.
            names.append(names[0])
            w.replace_symbols(fid, [(name, "function", 1 if n == len(names)-1 else n+1,
                                     f"definition {i} {n}") for n, name in enumerate(names)])
        w.commit()

        with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
            def reference(name, limit, offset):
                needle = name.strip().lower()
                if not needle:
                    return []
                rows = r.conn.execute(
                    "SELECT s.id,s.name,s.kind,s.line,s.text,f.id AS file_id,f.path,"
                    "f.name AS file_name,f.kind AS file_kind "
                    "FROM symbols s JOIN files f ON f.id=s.file_id "
                    "WHERE instr(s.lowered, ?) > 0 ORDER BY CASE WHEN s.lowered=? THEN 0 "
                    "WHEN instr(s.lowered, ?) = 1 THEN 1 ELSE 2 END,length(s.name),f.path,s.line "
                    "LIMIT ? OFFSET ?",
                    (needle, needle, needle, limit, max(0, offset)),
                ).fetchall()
                return [dict(row) for row in rows]

            for name in ("render", "Render", "render_extra", "render_", "get_item",
                         "get%", "rare", "missing", "\u0130", "i\u0307", "r\x00ender", ""):
                for limit, offset in ((1, 0), (40, 0), (20, 200), (40, 400),
                                      (10, -5), (0, 0), (-1, 0)):
                    assert r.find_symbols(name, limit, offset) == reference(name, limit, offset)

            traces = []
            r.conn.set_trace_callback(traces.append)
            try:
                assert len(r.find_symbols("render", 20)) == 20
            finally:
                r.conn.set_trace_callback(None)
            assert len([sql for sql in traces if "FROM symbols" in sql]) == 1
            assert "s.lowered = " in traces[0]

            # Removing exact names may force the ordinary fallback on the
            # same read-only Store; no cached tier decision can survive edits.
            for fid in ids:
                w.replace_symbols(fid, [("render_extra", "function", 1, "new")])
            w.commit()
            assert r.find_symbols("render", 20) == reference("render", 20, 0)
            assert all(row["name"] == "render_extra" for row in r.find_symbols("render", 20))
