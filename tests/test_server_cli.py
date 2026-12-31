from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from core.cli import main as cli_main
from core.server_cli import _parse_serve_args


class ServeArgumentTests(unittest.TestCase):
    def test_long_and_inline_options_match(self):
        expected = (Path("index.db"), "blob", 9123, True)
        self.assertEqual(
            _parse_serve_args([
                "--db", "index.db", "--vector-backend", "blob", "--port", "9123",
                "--no-browser",
            ]),
            expected,
        )
        self.assertEqual(
            _parse_serve_args([
                "--db=index.db", "--vector-backend=blob", "--port=9123", "--no-browser",
            ]),
            expected,
        )

    def test_negative_port_uses_argparse_compatible_path(self):
        self.assertEqual(_parse_serve_args(["--port", "-1"]), (None, "pack", -1, False))

    def test_invalid_values_keep_argparse_errors(self):
        for argv in (
            ["--vector-backend", "unknown"],
            ["--port", "fast"],
            ["--port"],
            ["--unknown"],
        ):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as raised:
                _parse_serve_args(argv)
            self.assertEqual(raised.exception.code, 2)

    def test_help_uses_standard_parser(self):
        with self.assertRaises(SystemExit) as raised:
            _parse_serve_args(["--help"])
        self.assertEqual(raised.exception.code, 0)

    def test_full_cli_preserves_global_options_before_serve(self):
        db_path = Path("global-index.db")
        with mock.patch("core.api.serve") as serve:
            self.assertEqual(cli_main([
                "--db", str(db_path), "--vector-backend", "blob", "serve",
                "--port", "9124", "--no-browser",
            ]), 0)

        serve.assert_called_once()
        self.assertEqual(serve.call_args.args[0], db_path)
        self.assertEqual(serve.call_args.args[1].vector_backend, "blob")
        self.assertEqual(serve.call_args.kwargs["port"], 9124)


if __name__ == "__main__":
    unittest.main()
