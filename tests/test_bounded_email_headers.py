import random

from core import store as store_mod
from core.store import Store, _email_headers_match, _pack_text

SEPARATORS = ["\n", "\r", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]


def _reference(text, froms, subjects):
    headers_from, headers_subj = [], []
    for line in text.lower().splitlines():
        if line.startswith("from:"):
            headers_from.append(line[5:].strip())
        elif line.startswith("subject:"):
            headers_subj.append(line[8:].strip())
    return all(any(v in h for h in headers_from) for v in froms) and all(any(v in h for h in headers_subj) for v in subjects)


def test_exact_header_match_with_all_splitlines_delimiters_and_unicode_context():
    for sep in SEPARATORS:
        text = sep.join(["FROM:Σ", "SUBJECT:ΟΣ", "From: İ and Σ", "ſubject: wrong", " from: fake", "Subject: report  ", "From: second", "body From: hidden"])
        terms = [(["ς"], ["ος"]), (["i\u0307", "second"], ["report"]), (["fake"], []), ([], ["wrong"]), (["hidden"], []), (["ς", "ς"], ["report"]), ([], []), ([], ["report "])]
        for froms, subjects in terms:
            assert _email_headers_match(text, froms, subjects) == _reference(text, froms, subjects)


def test_random_headers_match_legacy_lower_then_splitlines():
    rng = random.Random(938)
    prefixes = ["From:", "fRoM:", "Subject:", "SUBJECT:", "body From:", " From:", "ſubject:", "", "fromX:"]
    values = ["Σ", "Σ\u0345", "ΟΣ", "İ", "ß", "alpha", "汉字", "\u2003\t", "A_%", "\x00", "", "abc subject: def"]
    for _ in range(500):
        text = "".join(rng.choice(prefixes) + rng.choice(values) + rng.choice(SEPARATORS) for _ in range(32))
        for _ in range(8):
            froms = [rng.choice(values).lower() for _ in range(rng.randrange(3))]
            subjects = [rng.choice(values).lower() for _ in range(rng.randrange(3))]
            assert _email_headers_match(text, froms, subjects) == _reference(text, froms, subjects)


def test_real_store_large_headers_and_single_line_fallback(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    with Store(db, ram_bm25=False) as writer:
        writer.conn.execute("INSERT INTO dirs(path) VALUES(?)", (str(tmp_path),))
        large = "body of email text with no header\n" * 40000
        texts = ["From: archive\nSubject: report\n" + large + "\nFrom: Alice\nSubject: quarterly report",
                 "From: Bob\n" + large + "\nSubject: quarterly report",
                 "From: Alice\nSubject: quarterly report\n" + "x" * (1024*1024),
                 "From: Alice\nSubject: quarterly report"]
        for i, text in enumerate(texts):
            h, raw_len, block_size, offsets, data = _pack_text(text)
            writer.conn.execute("INSERT INTO file_texts(hash,raw_len,block_size,offsets,data) VALUES(?,?,?,?,?)", (h,raw_len,block_size,offsets,data))
            writer.conn.execute("INSERT INTO file_rows(dir_id,name,size,mtime,sha256,kind,indexed_at,text_hash) VALUES(?,?,?,?,?,?,?,?)", (1, f"email{i}.mbox", len(text), i, b"", "email", 0, h))
        writer.conn.commit()
    with Store(db, readonly=True, ram_bm25=False) as reader:
        monkeypatch.setenv("AUTOFIND_BOUNDED_EMAIL_HEADERS", "0")
        expected = reader.email_scope(["Alice"], ["quarterly", "report"])
        assert expected == {1, 3, 4}
        calls = []
        original = store_mod._email_headers_match
        def tracked(text, froms, subjects):
            calls.append(text.count("\n"))
            return original(text, froms, subjects)
        monkeypatch.setattr(store_mod, "_email_headers_match", tracked)
        monkeypatch.setenv("AUTOFIND_BOUNDED_EMAIL_HEADERS", "1")
        assert reader.email_scope(["Alice"], ["quarterly", "report"]) == expected
        assert len(calls) == 2 and min(calls) >= 40000
