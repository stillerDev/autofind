"""Necessary lexical guards must never alter source-symbol regex semantics."""
from __future__ import annotations

import random
import re

from core import symbols


def reference(text, language, limit=symbols.MAX_SYMBOLS):
    found = []
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "//", "*", "/*")):
            continue
        for kind, pattern in symbols.LANGUAGES.get(language, []):
            match = pattern.match(line)
            if match:
                # The Python built-in extractor validates Unicode XID names;
                # the lexical guard must still preserve that same contract.
                if (language == "python" and (kind, pattern) in symbols._ORIGINAL_PATTERNS["python"]
                        and not match.group(1).isidentifier()):
                    break
                name = match.group(1).strip("\"'`[]")
                if not name or len(name) > 120:
                    break
                found.append((name, kind, number, stripped[:symbols.MAX_TEXT_FIELD_CHARS]))
                if len(found) >= limit:
                    return found
                break
    return found


def test_guard_preserves_every_language_and_unicode_whitespace():
    rng = random.Random(2027)
    code = [
        "class Foo", "async def foo(", "def a(", "pub(crate) fn foo(",
        "pub fn foo(", "unsafe trait Trait", "const async unsafe extern \"C\" fn foo(",
        "impl<T> Trait for Foo<T>", "type Foo = i32;", "macro_rules! example",
        "type Foo struct", "func (p *T) Name(", "func Name[", "module Foo",
        "def self.hello?", "publicprivatefunction &name(", "final class Foo",
        "interface Foo", "EXPORT class NotMatched", "LeT value = () => x",
        "export default async function* foo(", "const fn = async (x) => x",
        "method(value) {", "async foo (x) {", "two_words () {", "function foo() {",
        "CREATE OR REPLACE TEMP TABLE IF NOT EXISTS \"one\"", "create function f",
        "@Annotation public static class Foo", "public static int method(",
        "private int val = 2;", "let value = index + offset;", "console.log(value);",
        "value = 1", "# class Hidden", "// function hidden(", "* return x",
        "default class Foo", "export abstract class Foo", "record Thing", "object Foo",
        "async functionfoo(", "pub(in crate::module) struct Foo", "public class X",
    ]
    whitespace = ["", " ", "  ", "\t", "\t ", "\u2003\u2003", "\u00a0", "\x1f "]
    for language in symbols.LANGUAGES:
        lines = [indent + line for indent in whitespace for line in code]
        for _ in range(1600):
            lines.append(rng.choice(whitespace) + rng.choice(code) + rng.choice(["", "!", "\u4e2d", "\u2003"]))
        rng.shuffle(lines)
        text = "\n".join(lines)
        assert [x.as_tuple() for x in symbols.extract(text, language)] == reference(text, language)
        for limit in (0, 1, 17, 100):
            assert [x.as_tuple() for x in symbols.extract(text, language, limit)] == reference(text, language, limit)


def test_mutated_pattern_table_disables_guard(monkeypatch):
    patterns = [*symbols.PYTHON, ("new", re.compile(r"^\s*magic\s+(\w+)"))]
    monkeypatch.setitem(symbols.LANGUAGES, "python", patterns)
    text = "magic custom_name\nvalue = 0\ndef foo("
    assert [s.as_tuple() for s in symbols.extract(text, "python")] == reference(text, "python")


def test_random_punctuation_and_identifier_lines_match_original_rules():
    rng = random.Random(1601)
    alphabet = "abcABC_019$!@(){}[]<>:*;=\u0410\u4e2d\U0001f600\u2003\t "
    prefixes = ["", "def", "async", "class", "function", "public", "var", "pub", "create", "impl"]
    lines = [rng.choice(prefixes) + "".join(rng.choices(alphabet, k=rng.randrange(35))) for _ in range(5000)]
    text = "\n".join(lines)
    for language in symbols.LANGUAGES:
        assert [x.as_tuple() for x in symbols.extract(text, language)] == reference(text, language)
