"""Ranked OCR/mail membership is scoped only after canonical candidate admission."""
import sqlite3
from unittest.mock import PropertyMock, patch

from core import search
from core.embed import HashingEmbedder
from core.store import Store


def test_scoped_ocr_and_email_preserve_exact_literal_headers_and_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_BOUNDED_EMAIL_HEADERS", "0")
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim, ram_bm25=False) as store:
        images = []
        emails = []
        for i in range(12):
            path = str(tmp_path / f"photo-{i:03d}.png")
            fid = store.upsert_file(path, 100, i, f"img{i}", "image")
            images.append(fid)
            text = "invoice \u00c9cole 100% a_b" if i % 2 == 0 else "ordinary report"
            store.upsert_image(path, fid, f"img{i}", 320, 240, 100, i, None, text, "test", None)
            mail_path = str(tmp_path / f"archive-{i:03d}.eml")
            mid = store.upsert_file(mail_path, 200, i, f"mail{i}", "email")
            emails.append(mid)
            sender = "Alice@example.test" if i % 2 == 0 else "Bob@example.test"
            subject = "Quarterly \u00c9cole report" if i % 2 == 0 else "Other report"
            store.replace_chunks(mid, [f"From: {sender}\nSubject: {subject}\nBody \nFrom: archive@example.test"])
        # OCR AND applies within one image row, not across rows sharing a file.
        store.upsert_image(
            str(tmp_path / "second-photo.png"), images[1], "repeated", 320, 240, 100, 1,
            None, "invoice", "test", None,
        )
        store.commit()

        image_ids = {images[0], images[1], images[3], 999999}
        mail_ids = {emails[0], emails[1], emails[3], 999999}
        ocr_terms = ["invoice", "\u00e9cole", "100%", "a_b"]
        froms, subjects = ["alice", "archive"], ["quarterly", "\u00e9cole"]
        expected_ocr = store.ocr_scope(ocr_terms) & image_ids
        expected_email = store.email_scope(froms, subjects) & mail_ids
        assert expected_ocr == {images[0]} and expected_email == {emails[0]}
        with patch.object(store, "_unseal_text", wraps=store._unseal_text) as decode:
            assert store.ocr_scope(ocr_terms, image_ids) == expected_ocr
            # One selected image has two OCR rows; others outside the pool
            # are not decoded merely to reject them afterwards.
            assert decode.call_count == 4
        with patch.object(store, "file_text", wraps=store.file_text) as read:
            assert store.email_scope(froms, subjects, mail_ids) == expected_email
            assert read.call_count == 3

        assert store.ocr_scope(ocr_terms, []) == set()
        assert store.email_scope(froms, subjects, []) == set()
        assert store.ocr_scope(ocr_terms, image_ids | {1 << 70}) == expected_ocr
        assert store.email_scope(froms, subjects, mail_ids | {1 << 70}) == expected_email
        limit = store.conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 2)
        try:
            assert store.ocr_scope(ocr_terms, image_ids) == expected_ocr
            assert store.email_scope(froms, subjects, mail_ids) == expected_email
        finally:
            store.conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)
        # Preserve the full canonical decrypt/header path for sealed readers.
        with patch.object(Store, "sealed", new_callable=PropertyMock, return_value=True):
            with patch.object(store, "_unseal_text", wraps=store._unseal_text) as decode:
                assert store.ocr_scope(ocr_terms, image_ids) == expected_ocr
                assert decode.call_count == 13
            with patch.object(store, "file_text", wraps=store.file_text) as read:
                assert store.email_scope(froms, subjects, mail_ids) == expected_email
                assert read.call_count == 12

        # Actual ranked and pure-filter pages retain totals, ordering, facets,
        # exact OCR literals and header predicates.
        canonical_ocr, canonical_email = store.ocr_scope, store.email_scope
        def full_ocr(terms, file_ids=None):
            return canonical_ocr(terms)
        def full_email(from_values, subject_values, file_ids=None):
            return canonical_email(from_values, subject_values)
        with patch.object(search.time, "time", return_value=1800000000.0):
            for query in (
                "photo-000 ocr:invoice ocr:100% ocr:a_b",
                "archive-000 from:alice subject:quarterly",
                "photo ocr:missing",
                "ocr:invoice",
                "from:alice",
            ):
                with (
                    patch.object(store, "ocr_scope", side_effect=full_ocr),
                    patch.object(store, "email_scope", side_effect=full_email),
                ):
                    expected = search.search_page(store, e, query, sort="newest", fuzzy_fast=False)
                with (
                    patch.object(store, "ocr_scope", wraps=canonical_ocr) as ocr,
                    patch.object(store, "email_scope", wraps=canonical_email) as email,
                ):
                    actual = search.search_page(store, e, query, sort="newest", fuzzy_fast=False)
                assert actual == expected
                if query.startswith("photo-000"):
                    assert ocr.call_args.args[1] is not None
                    assert actual.total == 1
                elif query.startswith("archive-000"):
                    assert email.call_args.args[2] is not None
                    assert 0 < actual.total < len(emails)
                elif query.startswith("ocr:"):
                    assert len(ocr.call_args.args) == 1
                elif query.startswith("from:"):
                    assert len(email.call_args.args) == 2



def test_filter_listing_narrows_membership_after_exact_metadata(tmp_path):
    e = HashingEmbedder()
    db = tmp_path / "listing.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        image_ids = []
        mail_ids = []
        for i in range(24):
            place = tmp_path / ("north" if i % 2 == 0 else "south")
            path = str(place / f"photo-{i:03}.png")
            fid = w.upsert_file(path, 100 + i, i, f"img{i}", "image")
            image_ids.append(fid)
            w.upsert_image(path, fid, f"img{i}", 320, 240, 100 + i, i, None,
                           "Invoice \u00c9cole a_b" if i % 3 == 0 else "other", "test", None)
            path = str(place / f"archive-{i:03}.eml")
            mid = w.upsert_file(path, 200 + i, i, f"mail{i}", "email")
            mail_ids.append(mid)
            w.replace_chunks(mid, ["From: Alice@example.test\nSubject: Quarterly" if i % 3 == 0 else
                                   "From: Bob@example.test\nSubject: Other"])
        w.commit()
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
        full = search._tag_collection_scope

        def baseline(store, parsed, eligible=None):
            return full(store, parsed)

        queries = (
            ("name:photo-000 ocr:invoice ocr:a_b ocr:\u00e9cole", {image_ids[0]}),
            ("name:archive-000 from:alice subject:quarterly", {mail_ids[0]}),
            ("type:image size:>120b ocr:invoice", set(image_ids[20:])),
            ("name:photo-001 -name:photo-001 ocr:invoice", set()),
        )
        for query, eligible_ids in queries:
            for sort in ("name", "newest", "oldest", "largest"):
                with patch.object(search, "_tag_collection_scope", side_effect=baseline):
                    expected = search.search_page(r, e, query, sort=sort, limit=2)
                with patch.object(search, "_tag_collection_scope", wraps=full) as scope:
                    actual = search.search_page(r, e, query, sort=sort, limit=2)
                    if eligible_ids:
                        assert scope.call_args.args[2] == eligible_ids
                    else:
                        scope.assert_not_called()
                assert actual == expected

        # Broad/unfiltered scope and sealed access use the original full scan.
        with patch.object(search, "_tag_collection_scope", wraps=full) as scope:
            search.search_page(r, e, "ocr:invoice", sort="name")
            assert len(scope.call_args.args) == 2
        with patch.object(Store, "sealed", new_callable=PropertyMock, return_value=True):
            with patch.object(search, "_tag_collection_scope", wraps=full) as scope:
                search.search_page(r, e, "type:image size:>120b ocr:invoice", sort="name")
                assert len(scope.call_args.args) == 2
