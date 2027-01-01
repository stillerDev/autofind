"""EPUB spine targets use ZIP's existing member lookup in spine order."""
from __future__ import annotations

import warnings
import zipfile

from core.extract.office import extract_epub


def test_spine_missing_duplicate_and_case_sensitive_names(tmp_path):
    path = tmp_path / "spine.epub"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("OEBPS/content.opf", """<package><manifest>
            <item id="a" href="A.xhtml"/><item id="b" href="b.xhtml"/>
            <item id="missing" href="missing.xhtml"/><item id="case" href="a.xhtml"/>
            </manifest><spine><itemref idref="b"/><itemref idref="missing"/>
            <itemref idref="a"/><itemref idref="case"/><itemref idref="b"/>
            </spine></package>""")
        archive.writestr("OEBPS/A.xhtml", "<p>First</p>")
        archive.writestr("OEBPS/b.xhtml", "<p>Old</p>")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            archive.writestr("OEBPS/b.xhtml", "<p>Second</p>")
    # ZIP duplicate member resolution remains the last member, like before.
    assert extract_epub(path) == "Second\nFirst\nSecond"


def test_without_spine_keeps_archive_order(tmp_path):
    path = tmp_path / "unordered.epub"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("z.xhtml", "<p>First</p>")
        archive.writestr("assets/cover.dat", "Unrelated")
        archive.writestr("a.HTML", "<p>Last</p>")
    assert extract_epub(path) == "First\nLast"
