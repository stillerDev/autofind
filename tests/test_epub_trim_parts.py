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


def test_epub_character_references_decode_once_and_preserve_visible_text(tmp_path: Path):
    path = tmp_path / "references.epub"
    target = "\u0434\u043e\u043a\u0443\u043c\u0435\u043d\u0442"
    numeric = "".join(f"&#{ord(character)};" for character in target)
    chapter = ("<html><body><p>" + numeric +
               " &amp;lt; &lt; &apos; &quot; &#x4e2d; &nbsp; &#160; "
               "&amp;#65; &unknown; &#0;</p></body></html>")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("chapter.xhtml", chapter)
    assert extract_epub(path) == target + " &lt; < ' \" \u4e2d &#65; &unknown; &#0;"


def test_epub_numeric_reference_text_is_searchable_in_index(tmp_path: Path):
    from core.config import IndexConfig
    from core.embed import HashingEmbedder
    from core.indexer import run_index
    from core.search import search_page
    from core.store import Store

    root = tmp_path / "corpus"
    root.mkdir()
    target = "\u0434\u043e\u043a\u0443\u043c\u0435\u043d\u0442"
    numeric = "".join(f"&#{ord(character)};" for character in target)
    path = root / "book.epub"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("chapter.xhtml", f"<html><body><p>{numeric}</p></body></html>")
        archive.writestr("book.opf", "<package><manifest><item id='one' href='chapter.xhtml'/>"
                         "</manifest><spine><itemref idref='one'/></spine></package>")
    embedder = HashingEmbedder()
    with Store(tmp_path / "index.db", embedder.name, embedder.dim) as store:
        run_index([root], IndexConfig(home=tmp_path / "profile"), store, embedder)
        fid = int(store.get_file(str(path))["id"])
        assert store.file_text(fid) == target
        assert [hit.file_id for hit in search_page(store, embedder, "content:" + target).hits] == [fid]
