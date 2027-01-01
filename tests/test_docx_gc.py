"""Opt-in DOCX cycle collection runs after library locals are released."""
from __future__ import annotations

import gc
import weakref
from unittest.mock import patch

import pytest

from core.extract import docx as extractor


def test_library_document_is_released_before_requested_collection(tmp_path, monkeypatch):
    docx = pytest.importorskip("docx")
    path = tmp_path / "sample.docx"
    doc = docx.Document()
    doc.add_paragraph("Invoice report")
    doc.save(path)
    del doc
    references = []
    original = docx.Document
    def load_document(path):
        loaded = original(path)
        references.append(weakref.ref(loaded))
        return loaded
    collection_calls = []
    def collect(generation):
        collection_calls.append(generation)
        assert references[-1]() is None  # document wrapper, not package cycle
        return 0
    before = gc.get_threshold()
    with patch.object(docx, "Document", load_document), patch.object(extractor.gc, "collect", collect):
        monkeypatch.setenv("AUTOFIND_DOCX_GC", "0")
        assert extractor.extract_docx(path) == "Invoice report"
        assert collection_calls == []
        monkeypatch.setenv("AUTOFIND_DOCX_GC", "1")
        assert extractor.extract_docx(path) == "Invoice report"
        assert collection_calls == [0]
        with patch.object(extractor.gc, "isenabled", return_value=False):
            assert extractor.extract_docx(path) == "Invoice report"
        assert collection_calls == [0]
        with patch.object(extractor, "_needs_bounded_path", return_value=True):
            assert extractor.extract_docx(path) == "Invoice report"
        assert collection_calls == [0]
    assert gc.get_threshold() == before


def test_collection_failure_does_not_change_success_or_original_error(tmp_path, monkeypatch):
    docx = pytest.importorskip("docx")
    path = tmp_path / "sample.docx"
    doc = docx.Document()
    doc.add_paragraph("Hello")
    doc.save(path)
    monkeypatch.setenv("AUTOFIND_DOCX_GC", "1")
    with patch.object(extractor.gc, "collect", side_effect=RuntimeError("cleanup")):
        assert extractor.extract_docx(path) == "Hello"
        with patch.object(extractor, "_document_text", side_effect=ValueError("original")):
            with pytest.raises(ValueError, match="original"):
                extractor.extract_docx(path)
