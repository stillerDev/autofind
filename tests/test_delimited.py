"""CSV/TSV extraction shaped like `pandas.head`.

Ports of Kensaku `delimited.rs`'s unit tests: delimiter sniffing, the row
shape, the column summary, quoted commas, embedded newlines, truncation and
the binary rejection.
"""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.extract import extract_text
from core.extract.delimited import (
    HEAD_ROWS,
    _cell_kind,
    _sniff,
    extract_delimited,
    extract_delimited_with_digest,
)


class SniffTests(unittest.TestCase):
    def test_comma_semicolon_and_tab_are_distinguished(self):
        self.assertEqual(_sniff("a,b,c\n1,2,3\n4,5,6\n", ","), ",")
        self.assertEqual(_sniff("a;b;c\n1;2;3\n4;5;6\n", ","), ";")
        self.assertEqual(_sniff("a\tb\tc\n1\t2\t3\n4\t5\t6\n", ","), "\t")

    def test_hint_wins_a_tie(self):
        # Single-column rows agree on everything; the hint must decide.
        self.assertEqual(_sniff("a\n1\n2\n", "\t"), "\t")
        self.assertEqual(_sniff("a\n1\n2\n", ","), ",")

    def test_quoted_commas_do_not_confuse_the_sniffer(self):
        text = 'name,note\n"-alpha","2,500 total"\n"beta","3,000"\n'
        self.assertEqual(_sniff(text, ","), ",")


class RowShapeTests(unittest.TestCase):
    def test_combined_read_hashes_the_full_file_and_matches_bounded_extract(self):
        content = b"n,value\n" + b"1,alpha\n" * 200
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "large.csv"
            path.write_bytes(content)
            digest, combined = extract_delimited_with_digest(path, max_bytes=128)
            expected = extract_delimited(path, max_bytes=128)
        self.assertEqual(digest, hashlib.sha256(content).digest())
        self.assertEqual(combined, expected)

    def test_buffered_prefix_and_multi_buffer_tail_are_hashed_exactly_once(self):
        content = b"n,value\n" + b"1,alpha\n" * 180_000
        expected_digest = hashlib.sha256(content).digest()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "large.csv"
            path.write_bytes(content)
            # Include a partial BufferedReader buffer and multiple readinto
            # buffers. The digest must cover all bytes, not just the prefix.
            for cap in (0, 1, 8193, 256 * 1024 + 1, len(content), len(content) + 1):
                with self.subTest(cap=cap):
                    digest, text = extract_delimited_with_digest(path, max_bytes=cap)
                    self.assertEqual(digest, expected_digest)
                    self.assertEqual(text, extract_delimited(path, max_bytes=cap))
                    self.assertEqual(
                        extract_delimited_with_digest(path, max_bytes=cap,
                                                      expected_digest=expected_digest),
                        (expected_digest, ""),
                    )

    def test_digest_hint_skips_parse_only_after_full_file_hash(self):
        from core.extract import delimited

        content = b"n,value\n" + b"1,alpha\n" * 200
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "large.csv"
            path.write_bytes(content)
            digest = hashlib.sha256(content).digest()
            with mock.patch.object(
                delimited, "_extract_delimited_data", wraps=delimited._extract_delimited_data,
            ) as parse:
                self.assertEqual(
                    extract_delimited_with_digest(path, max_bytes=128, expected_digest=digest),
                    (digest, ""),
                )
                parse.assert_not_called()
                # A changed byte beyond the sampled prefix is still hashed.
                updated = content[:-2] + b"z\n"
                path.write_bytes(updated)
                new_digest, result = extract_delimited_with_digest(
                    path, max_bytes=128, expected_digest=digest,
                )
                self.assertEqual(new_digest, hashlib.sha256(updated).digest())
                self.assertNotEqual(new_digest, digest)
                parse.assert_called_once()
                self.assertEqual(result, extract_delimited(path, max_bytes=128))

    def test_rows_become_column_value_pairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "table.csv"
            path.write_text(
                "name,plan\nanna,pro\noleg,team\n", encoding="utf-8"
            )
            text = extract_delimited(path)
        self.assertIn('columns: name (text), plan (text)', text)
        self.assertIn('name = "anna", plan = "pro"', text)
        self.assertIn('name = "oleg", plan = "team"', text)

    def test_types_are_inferred_from_the_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mixed.csv"
            path.write_text("n,price,who\n1,1.5,a\n2,2,b\n", encoding="utf-8")
            text = extract_delimited(path)
        self.assertIn("n (integer)", text)
        self.assertIn("price (number)", text)
        self.assertIn("who (text)", text)

    def test_one_float_turns_an_integer_column_into_a_number(self):
        self.assertEqual(_cell_kind("2", "integer"), "integer")
        self.assertEqual(_cell_kind("2.5", "integer"), "number")
        self.assertEqual(_cell_kind("2", "number"), "number")
        self.assertEqual(_cell_kind("x", "integer"), "text")
        self.assertEqual(_cell_kind("", "integer"), "integer")

    def test_quoted_field_with_comma_and_embedded_newline(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "quoted.csv"
            path.write_text(
                'who,note\n"smith","line one\nline two, still"\n',
                encoding="utf-8",
            )
            text = extract_delimited(path)
        self.assertIn('note = "line one line two, still"', text, "newline flattened")

    def test_header_only_file_indexes_its_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "empty.csv"
            path.write_text("a,b,c\n", encoding="utf-8")
            self.assertEqual(extract_delimited(path), "a, b, c")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "blank.csv"
            path.write_text("\n\n", encoding="utf-8")
            self.assertEqual(extract_delimited(path), "")

    def test_head_rows_cap_marks_the_summary(self):
        rows = "".join(f"{i}\n" for i in range(300))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "long.csv"
            path.write_text("n\n" + rows, encoding="utf-8")
            text = extract_delimited(path)
        self.assertIn("columns (first rows sampled):", text)
        self.assertEqual(len(text.splitlines()), HEAD_ROWS + 1)

    def test_byte_cap_keeps_whole_rows_and_drops_the_half_record(self):
        rows = "".join("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n" for _ in range(100))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wide.csv"
            path.write_text("n\n" + rows, encoding="utf-8")
            with mock.patch.object(
                __import__("core.extract.delimited", fromlist=["HEAD_ROWS"]),
                "HEAD_ROWS",
                10_000,
            ):
                text = extract_delimited(path, max_bytes=200)
        self.assertTrue(text.startswith("columns:"))
        self.assertNotIn("aa\n", text.splitlines()[-1] + "\n")
        for line in text.splitlines()[1:]:
            self.assertTrue(line.endswith('"'), f"whole row kept: {line!r}")

    def test_byte_cap_drops_incomplete_quoted_multiline_record(self):
        complete = b'name,note\nalpha,"complete' + b" " * 120 + b'\nmultiline"\n'
        partial = b'beta,"unfinished\nmiddle\n'
        content = complete + partial + b'tail"\n'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "quoted.csv"
            path.write_bytes(content)
            cap = len(complete + partial) + 1
            expected = 'columns: name (text), note (text)\nname = "alpha", note = "complete multiline"'
            for stream in ("0", "1"):
                with self.subTest(stream=stream), \
                     mock.patch.dict("os.environ", {"AUTOFIND_STREAM_DELIMITED_LINES": stream}), \
                     mock.patch("core.extract.delimited._STREAM_DELIMITED_MIN_CHARS", 0):
                    self.assertEqual(extract_delimited(path, max_bytes=cap), expected)
                    self.assertEqual(extract_delimited_with_digest(path, max_bytes=cap),
                                     (hashlib.sha256(content).digest(), expected))
                    self.assertIn('name = "beta", note = "unfinished middle tail"',
                                  extract_delimited(path))

    def test_complete_malformed_csv_keeps_existing_best_effort_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "malformed.csv"
            path.write_bytes(b'name,note\nalpha,"unfinished')
            self.assertIn('name = "alpha", note = "unfinished"', extract_delimited(path))

    def test_utf16_with_bom_decodes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "unicode.csv"
            path.write_bytes("name\nанна\n".encode("utf-16"))
            text = extract_delimited(path)
        self.assertIn('name = "анна"', text)

    def test_utf16_truncated_prefix_keeps_complete_rows_and_hash(self):
        for codec, bom in (("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff")):
            prefix = bom + "name,value\nalpha,42\n".encode(codec)
            content = prefix + "\U0001f600,tail\n".encode(codec)
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "unicode.csv"
                path.write_bytes(content)
                for extra in (1, 2, 3):
                    # Stop within a code unit or surrogate pair in the next row.
                    with self.subTest(codec=codec, extra=extra):
                        cap = len(prefix) + extra
                        expected = 'columns: name (text), value (integer)\nname = "alpha", value = "42"'
                        self.assertEqual(extract_delimited(path, max_bytes=cap), expected)
                        self.assertEqual(extract_delimited_with_digest(path, max_bytes=cap),
                                         (hashlib.sha256(content).digest(), expected))

    def test_malformed_complete_utf16_still_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "malformed.csv"
            path.write_bytes("name,value\nalpha,42\n".encode("utf-16") + b"\x00")
            self.assertEqual(extract_delimited(path), "")
            valid_prefix = b"\xff\xfe" + "name,value\nalpha,42\n".encode("utf-16-le")
            invalid = valid_prefix + b"\x00\xdc" + "next,row\n".encode("utf-16-le")
            path.write_bytes(invalid + "later,row\n".encode("utf-16-le"))
            # A malformed interior low surrogate is still rejected even
            # when the overall file exceeds the read window.
            self.assertEqual(extract_delimited(path, max_bytes=len(invalid)), "")

    def test_binary_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "noisy.csv"
            path.write_bytes(b"a,b\n\x00\x01\x00\x02garbage\xff\xfe\n")
            self.assertEqual(extract_delimited(path), "")

    def test_through_the_dispatcher_as_text_kind(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sheet.csv"
            path.write_text("city,pop\nmoscow,12500000\n", encoding="utf-8")
            text = extract_text(path, "text")
        self.assertIn('city = "moscow"', text)


if __name__ == "__main__":
    unittest.main()
