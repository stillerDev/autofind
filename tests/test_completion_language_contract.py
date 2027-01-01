import json
import re
from pathlib import Path

from core.query import LANG_EXT, understand


def test_frontend_language_suggestions_match_backend_language_filter():
    source = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text(encoding="utf-8")
    start = source.index("const TOKEN_VALUES =")
    end = source.index("const TOKEN_KINDS", start)
    match = re.search(r"\blang:\s*(\[[^\]]+\])", source[start:end])
    assert match
    choices = json.loads(match.group(1))
    assert set(choices) == set(LANG_EXT)
    for choice in choices:
        parsed = understand("lang:" + choice)
        assert not parsed.hints
        assert parsed.exts == LANG_EXT[choice]
