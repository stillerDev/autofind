"""FB2 grouped cleanup preserves historical regex semantics and cap boundaries."""
from __future__ import annotations

import random
from unittest import mock

import pytest

from core.extract import fb2


def _reference_parts(text, cap):
    matches = fb2._FB2_PARTS.findall(text)
    if not matches:
        return None
    cleaned = [fb2._FB2_MARKUP.sub("", part).strip() for part in matches]
    return "\n".join(part for part in cleaned if part)[:cap]


def test_group_boundaries_and_newline_caps_exact():
    text = "<body>" + "".join(f"<p>\u0421\u0447\u0435\u0442 {i:04d} <b>\u6c49\u5b57</b></p>" for i in range(1200)) + "</body>"
    full = _reference_parts(text, 100000)
    assert full is not None
    boundaries = [0, 1, 2, 13, len(full)-1, len(full), len(full)+1]
    newline_positions = [i for i, char in enumerate(full) if char == "\n"]
    for row in (0, 510, 511, 512, 1022, 1023, 1024):
        position = newline_positions[row]
        boundaries.extend((position, position+1, position+2))
    for cap in boundaries:
        assert fb2._fb2_stream_parts(text, cap) == full[:cap]


@pytest.mark.parametrize("data", [
    b"<body><p>one <b>bold</b></p><p>two</p></body>",
    b"<body><p> </p><p><tag/></p></body>",
    b"<body><section>no known tags</section></body>",
    b"<title><p>nested title</p></title><annotation>annotation</text-author>",
    b"\xef\xbb\xbf<body><p>\xff\xfe invalid UTF8</p><p>x</p></body>",
    "\ufeff<body><p>\u0421\u0447\u0435\u0442 \u6c49\u5b57 \U0001f600</p><text-author>\u042f</text-author></body>".encode("utf-8"),
    b"non XML <p>text</p>",
    b" <P>before </TITLE><p broken",
])
def test_actual_extractor_truncated_bytes_and_fallback(tmp_path, monkeypatch, data):
    path = tmp_path / "synthetic.fb2"
    path.write_bytes(data)
    monkeypatch.setattr(fb2, "_FB2_STREAM_MIN_BYTES", 0)
    for cap in (-1, 0, 1, 2, 7, len(data)//2, len(data), len(data)+20):
        monkeypatch.setenv("AUTOFIND_STREAM_FB2_PARTS", "0")
        expected = fb2.extract_fb2(path, cap)
        monkeypatch.setenv("AUTOFIND_STREAM_FB2_PARTS", "1")
        assert fb2.extract_fb2(path, cap) == expected
    path.unlink()


def test_random_regex_match_semantics():
    rng = random.Random(2027)
    alphabet = ["<p>", "</p>", "<title>", "</annotation>", "<b>", "</b>", "<text-author>",
                "</text-author>", " text ", "\n\t", "\u6c49\u5b57", "\U0001f600"]
    for _ in range(300):
        text = "".join(rng.choices(alphabet, k=rng.randrange(1, 100)))
        cap = rng.randrange(0, 150)
        assert fb2._fb2_stream_parts(text, cap) == _reference_parts(text, cap)


def test_small_file_keeps_legacy_regex_list(tmp_path, monkeypatch):
    path = tmp_path / "small.fb2"
    path.write_text("<body><p>small text</p></body>", encoding="utf-8")
    monkeypatch.setenv("AUTOFIND_STREAM_FB2_PARTS", "1")
    with mock.patch.object(fb2, "_fb2_stream_parts", side_effect=AssertionError("small path changed")):
        assert fb2.extract_fb2(path) == "small text"



@pytest.mark.parametrize("stream", ["0", "1"])
def test_fb2_character_references_decode_after_markup_removal(tmp_path, monkeypatch, stream):
    path = tmp_path / "references.fb2"
    path.write_text(
        "<FictionBook><body><p>Research &amp; Development &lt;literal&gt; "
        "&#x0410; &#128512; &quot;quote&quot; &apos;text&apos;</p>"
        "<p>&amp;lt; &unknown; &#0; &#9999999999999999999999;</p></body></FictionBook>",
        encoding="utf-8",
    )
    monkeypatch.setattr(fb2, "_FB2_STREAM_MIN_BYTES", 0)
    monkeypatch.setenv("AUTOFIND_STREAM_FB2_PARTS", stream)
    expected = "Research & Development <literal> \u0410 \U0001f600 \"quote\" 'text'\n&lt; &unknown; &#0; &#9999999999999999999999;"
    assert fb2.extract_fb2(path) == expected
    # Character cap remains in the decoded output, not escaped spelling.
    for cap in range(len(expected) + 2):
        text = path.read_text(encoding="utf-8")
        assert fb2._fb2_stream_parts(text, cap) == expected[:cap]



def test_fb2_numeric_character_references_become_searchable_text(tmp_path):
    from core.config import IndexConfig
    from core.embed import HashingEmbedder
    from core.indexer import run_index
    from core.search import search_page
    from core.store import Store

    root = tmp_path / "corpus"
    root.mkdir()
    target = "\u0434\u043e\u043a\u0443\u043c\u0435\u043d\u0442"
    encoded = "".join(f"&#{ord(char)};" for char in target)
    path = root / "book.fb2"
    path.write_text("<FictionBook><body><p>" + encoded + "</p></body></FictionBook>", encoding="utf-8")
    embedder = HashingEmbedder()
    with Store(tmp_path / "index.db", embedder.name, embedder.dim) as store:
        run_index([root], IndexConfig(home=tmp_path / "profile"), store, embedder)
        fid = int(store.get_file(str(path))["id"])
        assert store.file_text(fid) == target
        page = search_page(store, embedder, "content:" + target)
        assert [hit.file_id for hit in page.hits] == [fid]


@pytest.mark.parametrize("encoding,codec", [
    ("windows-1251", "cp1251"), ("cp1251", "cp1251"), ("KOI8-R", "koi8-r"),
    ("koi8-u", "koi8-u"), ("ISO-8859-5", "iso8859-5"), ("cp866", "cp866"),
])
@pytest.mark.parametrize("stream", ["0", "1"])
def test_fb2_uses_declared_legacy_xml_encoding(tmp_path, monkeypatch, encoding, codec, stream):
    path = tmp_path / "russian.fb2"
    title = "\u0420\u0443\u0441\u0441\u043a\u0430\u044f \u043a\u043d\u0438\u0433\u0430"
    body = "\u041f\u0440\u0438\u0432\u0435\u0442 \u043c\u0438\u0440"
    path.write_bytes((f'<?xml version="1.0" encoding="{encoding}"?>'
                      f'<FictionBook><body><title>{title}</title><p>{body}</p>'
                      '</body></FictionBook>').encode(codec))
    monkeypatch.setattr(fb2, "_FB2_STREAM_MIN_BYTES", 0)
    monkeypatch.setenv("AUTOFIND_STREAM_FB2_PARTS", stream)
    assert fb2.extract_fb2(path) == title + "\n" + body


def test_fb2_unknown_xml_encoding_keeps_utf8_fallback(tmp_path):
    path = tmp_path / "unknown.fb2"
    path.write_bytes(b'<?xml version="1.0" encoding="unknown-codec"?>'
                     b'<FictionBook><body><p>ordinary text \xff</p></body></FictionBook>')
    assert fb2.extract_fb2(path) == "ordinary text \ufffd"


def test_fb2_processing_instruction_is_not_an_encoding_declaration(tmp_path):
    path = tmp_path / "utf8.fb2"
    title = "\u0420\u0443\u0441\u0441\u043a\u0430\u044f \u043a\u043d\u0438\u0433\u0430"
    path.write_text('<?xml-stylesheet type="text/xsl" encoding="windows-1251"?>'
                    f'<FictionBook><body><p>{title}</p></body></FictionBook>', encoding="utf-8")
    assert fb2.extract_fb2(path) == title


def test_fb2_declared_cp1251_becomes_searchable_content(tmp_path):
    from core.config import IndexConfig
    from core.embed import HashingEmbedder
    from core.indexer import run_index
    from core.search import search_page
    from core.store import Store

    root = tmp_path / "corpus"
    root.mkdir()
    target = "\u0434\u043e\u043a\u0443\u043c\u0435\u043d\u0442"
    path = root / "book.fb2"
    path.write_bytes(("<?xml version='1.0' encoding='windows-1251'?>"
                      f"<FictionBook><body><p>{target}</p></body></FictionBook>").encode("cp1251"))
    embedder = HashingEmbedder()
    with Store(tmp_path / "index.db", embedder.name, embedder.dim) as store:
        run_index([root], IndexConfig(home=tmp_path / "profile"), store, embedder)
        fid = int(store.get_file(str(path))["id"])
        assert store.file_text(fid) == target
        assert [hit.file_id for hit in search_page(store, embedder, "content:" + target).hits] == [fid]
