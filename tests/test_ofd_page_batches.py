"""OFD page batches preserve original text extraction and byte ceilings."""
from __future__ import annotations

import random
import re
import zipfile
from unittest.mock import patch

from core.extract import fb2


def _legacy_parts(body):
    chunks = re.findall(r"<(?:TextCode|Content)[^>]*>(.*?)</(?:TextCode|Content)>", body, re.DOTALL | re.IGNORECASE)
    yield from (cleaned for chunk in chunks if (cleaned := re.sub(r"<[^>]+>", "", chunk).strip()))


def test_exact_batches_for_random_text_nodes():
    rng = random.Random(44)
    values = ["", " ", "\r\n", "first", "second", "\u4e2d\u6587", "<b>nested</b>", "<broken", "<a>\n</a>", "&amp;", "bad \ufffd"]
    for count in (0, 1, 511, 512, 513, 2048, 10000):
        page = "".join(f"<{tag}>{value}</{tag}>" for tag, value in zip(rng.choices(["TextCode", "Content", "textcode"], k=count), rng.choices(values, k=count)))
        assert " ".join(fb2._ofd_parts(page)) == " ".join(_legacy_parts(page))


def test_actual_zip_pages_preserve_empty_nodes_invalid_utf8_and_cap(tmp_path):
    file = tmp_path / "sample.ofd"
    with zipfile.ZipFile(file, "w") as z:
        z.writestr("OFD.xml", "<Root><TextCode>Metadata</TextCode></Root>")
        z.writestr("Doc/Pages/0.xml", "<TextCode> </TextCode><TextCode>first</TextCode>" * 700)
        z.writestr("Doc/empty.xml", "<Content> </Content>")
        z.writestr("Doc/Pages/2.xml", b"<TextCode>bad\xff data</TextCode><Content><b>end</b></Content>")
        z.writestr("Doc/Pages/3.xml", "<TextCode>later node</TextCode>" * 1000)
    for cap in (0, 100, 10000, 50000, 1000000):
        with patch.object(fb2, "_ofd_parts", _legacy_parts):
            expected = fb2.extract_oofd(file, cap)
        assert fb2.extract_oofd(file, cap) == expected


def test_batch_count_is_bounded_by_nonempty_nodes():
    page = "<TextCode>first</TextCode><TextCode> </TextCode>" * 1300
    parts = list(fb2._ofd_parts(page))
    assert len(parts) == 3
    assert [len(part.split()) for part in parts] == [512, 512, 276]
