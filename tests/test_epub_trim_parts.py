import zipfile
from pathlib import Path

from core.extract.office import _strip_markup, extract_epub


def test_epub_trims_each_part_without_changing_markup_or_spine_order(tmp_path: Path):
    path = tmp_path / "book.epub"
    chapters = {
        "a.xhtml": "<html>\n\u2003<span>\u043f\u0440\u0438\u0432\u0435\u0442 &amp; world</span>\t</html>".encode(),
        "b.xhtml": b"<html>\n<style>hidden</style>\t</html>",
        "c.xhtml": b"<p>\nA\xff &lt; C\t\t&quot;x&quot;</p>\n",
        "d.xhtml": "<p>\u2003\u2003\n</p>".encode(),
    }
    # Deliberately reverse file order, repeat a spine reference and skip a
    # missing member; empty chapters still consume their slot in the spine.
    order = ["c.xhtml", "b.xhtml", "missing.xhtml", "a.xhtml", "c.xhtml", "d.xhtml"]
    with zipfile.ZipFile(path, "w") as archive:
        for name, blob in chapters.items():
            archive.writestr("OEBPS/" + name, blob)
        manifest = "".join(f'<item id="{i}" href="{name}"/>' for i, name in enumerate(order))
        spine = "".join(f'<itemref idref="{i}"/>' for i in range(len(order)))
        archive.writestr("OEBPS/book.opf", f"<package><manifest>{manifest}</manifest><spine>{spine}</spine></package>")
    raw_parts = [_strip_markup(chapters[name]) for name in order if name in chapters]
    assert extract_epub(path) == "\n".join(part.strip() for part in raw_parts if part.strip())


def test_epub_empty_and_whitespace_parts_are_skipped_in_fallback_file_order(tmp_path: Path):
    path = tmp_path / "book.epub"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("z.htm", "<p>  first  </p>")
        archive.writestr("a.html", "<p>\u2003\t\n</p>")
        archive.writestr("b.xhtml", "\n<p>last</p>\n")
    assert extract_epub(path) == "first\nlast"
