"""The fast parser is an implementation shortcut, not a second CLI grammar."""
import pytest

from core import cli


@pytest.mark.parametrize("argv", [
    ["search", "invoice"],
    ["--db", "index.db", "search", "two words", "--local", "--json", "-n", "20"],
    ["--db=index.db", "--vector-backend=blob", "search", "a", "b", "--sort", "newest"],
    ["--d", "index.db", "search", "invoice", "--loc", "--lim", "3"],
    ["search", "invoice", "--offset", "2", "--candidates", "100", "--kind", "text", "--files"],
    ["search", "--embedder", "auto", "--", "--help"],
    ["open", "search"],
    ["--db", "search", "stats"],
])
def test_search_shortcut_parses_same_namespace(argv):
    expected = cli._build_cli_parser().parse_args(argv)
    assert cli._parse_cli_args(argv) == expected


@pytest.mark.parametrize("argv", [
    ["--help", "search"],
    ["search", "--help"],
    ["search", "--he"],
    ["search", "-h"],
    ["search"],
    ["search", "invoice", "--unknown"],
    ["search", "invoice", "--sort", "bad"],
    ["search", "invoice", "-n", "bad"],
    ["--vector-backend", "bad", "search", "invoice"],
    ["unknown", "search"],
    ["open", "search", "--help"],
])
def test_search_shortcut_preserves_help_and_errors(argv, capsys):
    with pytest.raises(SystemExit) as baseline:
        cli._build_cli_parser().parse_args(argv)
    expected = capsys.readouterr()
    with pytest.raises(SystemExit) as candidate:
        cli._parse_cli_args(argv)
    actual = capsys.readouterr()
    assert candidate.value.code == baseline.value.code
    assert actual == expected


def test_common_success_does_not_build_unrelated_commands(monkeypatch):
    build = cli._build_cli_parser
    calls = []

    def spy(*, search_only=False):
        calls.append(search_only)
        return build(search_only=search_only)

    monkeypatch.setattr(cli, "_build_cli_parser", spy)
    assert cli._parse_cli_args(["search", "invoice"]).query == ["invoice"]
    assert calls == [True]
