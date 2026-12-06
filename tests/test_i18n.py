"""Three languages, one dictionary.

The rule this file enforces is the one that always rots first: a string is added
in English, ships, and the Russian or Chinese interface keeps saying the old
thing. The dictionary is checked against itself (key parity across en/ru/zh),
against the markup (`data-i18n` attributes), against the code (`t("…")` calls),
against the search engine (`chip.*` and `hint.*` kinds the parser can emit) and
against itself for honesty: a Chinese value that still *is* the English string
is not a translation, and a value that drops a `{placeholder}` prints garbage.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from core.query import _TYPE_RULES as TYPE_RULES
from core.query import CHIP_TEMPLATES, HINT_TEMPLATES

WEB = Path(__file__).resolve().parents[1] / "web"
I18N = WEB / "i18n.js"
APP = WEB / "app.js"
PAGE = WEB / "index.html"
MINIMAL = WEB / "minimal.js"
SCREENS = WEB / "minimal-screens.js"

# Keys that are built by concatenation, so no literal `t("…")` call mentions
# them: `plural(n, "group.snapshot")` and friends.
PLURAL_BASES = [
    "group.snapshot", "group.copy", "group.version",
    "status.files", "unit.files", "unit.chunks",
]


def _block(source: str, lang: str) -> str:
    match = re.search(rf"\n  {lang}: \{{(.*?)\n  \}},", source, re.S)
    if match is None:
        raise AssertionError(f"no `{lang}` block in i18n.js")
    return match.group(1)


def keys(lang: str) -> set[str]:
    return set(re.findall(r'^\s*"([\w.]+)":', _block(I18N.read_text(encoding="utf-8"), lang), re.M))


LANGS = ("en", "ru", "zh")


def _object_block(source: str, name: str) -> str:
    """The `{...}` body of `const NAME = { ... }`, braces balanced."""
    start = source.index(f"const {name} = {{")
    opening = source.index("{", start)
    depth = 0
    for index in range(opening, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[opening:index + 1]
    raise AssertionError(f"unterminated {name}")


def _pairs(block: str) -> dict[str, str]:
    """`"key": "value"` pairs, double- or single-quoted.

    Values that hold a double quote are written with single quotes (the
    typographic quotes around `{value}` in `hint.did_you_mean` are one such
    case), so a double-quote-only pattern silently drops real keys.
    """
    found = re.findall(
        r'"([\w.]+)":\s*(?:"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\')',
        block,
    )
    return {key: double or single for key, double, single in found}


def english_strings() -> dict[str, str]:
    """The dictionary as the browser sees it, not as the file spells it.

    The base `I18N.en` block holds 520 keys and three `Object.assign` calls at
    the bottom of the file add the rest — the classic extras and the whole
    minimal menu. Reading only the base block undercounts the dictionary by
    about a third and hides every minimal string from every check here, which
    is how a broken `{total}` reached the setup screen.
    """
    source = I18N.read_text(encoding="utf-8")
    merged = _pairs(_block(source, "en"))
    for name in ("I18N_EXTRA_EN", "I18N_EXTRA_MINIMAL_EN"):
        merged.update(_pairs(_object_block(source, name)))
    return merged


def _t_calls_with_object(source: str):
    """Yield (key, object body) for every `t("key", { ... })` call."""
    for match in re.finditer(r'\bt\(\s*"([\w.]+)"\s*,\s*\{', source):
        opening = match.end() - 1
        depth = 0
        for index in range(opening, len(source)):
            if source[index] == "{":
                depth += 1
            elif source[index] == "}":
                depth -= 1
                if depth == 0:
                    yield match.group(1), source[opening + 1:index]
                    break


class DictionaryTests(unittest.TestCase):
    def test_all_three_languages_have_the_same_keys(self):
        english = keys("en")
        for lang in ("ru", "zh"):
            other = keys(lang)
            self.assertEqual(sorted(english - other), [], f"missing in {lang}")
            self.assertEqual(sorted(other - english), [], f"extra in {lang}")

    def test_english_is_the_default(self):
        source = I18N.read_text(encoding="utf-8")
        self.assertIn('const DEFAULT_LANG = "en"', source)

    def test_the_calendar_has_twelve_months_and_seven_days(self):
        # The calendar is ours, so its words are ours too: a comma list that is
        # one word short would silently misname a month.
        source = I18N.read_text(encoding="utf-8")
        for lang in LANGS:
            block = _block(source, lang)
            months = re.search(r'"cal\.months": "([^"]*)"', block).group(1)
            days = re.search(r'"cal\.weekdays": "([^"]*)"', block).group(1)
            self.assertEqual(len(months.split(",")), 12, f"{lang}: months")
            self.assertEqual(len(days.split(",")), 7, f"{lang}: weekdays")

    def test_plural_bases_have_three_forms(self):
        english = keys("en")
        for lang in ("ru", "zh"):
            other = keys(lang)
            for base in PLURAL_BASES:
                for form in ("one", "few", "many"):
                    key = f"{base}.{form}"
                    self.assertIn(key, english)
                    self.assertIn(key, other)

    def test_no_empty_strings(self):
        source = I18N.read_text(encoding="utf-8")
        self.assertEqual(re.findall(r'":\s*"",', source), [])


# Chinese-value honesty (translated, placeholders kept, CJK present) lives in
# tests/test_i18n_zh.py — one fence, in one place, with its own whitelist.


class MarkupTests(unittest.TestCase):
    def test_every_data_i18n_attribute_names_a_real_key(self):
        english = keys("en")
        page = PAGE.read_text(encoding="utf-8")
        used = set(re.findall(r'data-i18n(?:-placeholder|-title|-aria)?="([\w.]+)"', page))
        self.assertTrue(used)
        self.assertEqual(sorted(used - english), [])


class CodeTests(unittest.TestCase):
    def test_every_literal_t_call_names_a_real_key(self):
        english = set(english_strings())
        used_any = set()
        for path in (APP, MINIMAL, SCREENS):
            used = set(re.findall(r'\bt\("([\w.]+)"', path.read_text(encoding="utf-8")))
            used_any |= used
            self.assertEqual(sorted(used - english), [], path.name)
        self.assertTrue(used_any)

    def test_every_t_call_fills_the_placeholders_its_string_has(self):
        # The setup screen showed "55 499 / {total} файлов" because the caller
        # passed `all` where the string said `{total}`. Nothing caught it: the
        # key existed, the call compiled, and t() leaves an unknown placeholder
        # verbatim. Every placeholder must be given a value, in every script.
        strings = english_strings()
        for path in (APP, MINIMAL, SCREENS):
            source = path.read_text(encoding="utf-8")
            for key, body in _t_calls_with_object(source):
                template = strings.get(key)
                self.assertIsNotNone(template, f"{path.name}: unknown key {key}")
                wanted = set(re.findall(r"\{(\w+)\}", template))
                given = set(re.findall(r"(\w+)\s*:", body))
                given |= {
                    part.strip() for part in body.split(",")
                    if re.fullmatch(r"\s*\w+\s*", part)
                }
                self.assertEqual(
                    sorted(wanted - given), [],
                    f'{path.name}: t("{key}", {{…}}) leaves {template!r} unfilled',
                )

    def test_no_russian_is_left_in_the_script(self):
        # Cyrillic outside of a comment means a string that was never extracted.
        # The boot screen's greeting table is the one legitimate exception: it is
        # data — "Привет" is a word in a language, not a piece of the interface.
        source = APP.read_text(encoding="utf-8")
        # Blank out block comments but keep their newlines, so the line numbers
        # in a failure message still point at the file.
        source = re.sub(
            r"/\*.*?\*/",
            lambda match: re.sub(r"[^\n]", " ", match.group(0)),
            source,
            flags=re.S,
        )
        offenders = []
        in_greetings = False
        for number, line in enumerate(source.splitlines(), start=1):
            if "const BOOT_GREETINGS" in line:
                in_greetings = True
            if in_greetings:
                if line.strip() == "];":
                    in_greetings = False
                continue
            code = line.split("//", 1)[0]
            if re.search(r"[А-Яа-яЁё]", code):
                offenders.append(f"{number}: {line.strip()}")
        self.assertEqual(offenders, [])


class EngineContractTests(unittest.TestCase):
    """The parser speaks kinds; the interface owns the words for them."""

    def test_every_chip_kind_has_a_label(self):
        english = keys("en")
        for kind in CHIP_TEMPLATES:
            self.assertIn(f"chip.{kind}", english)
            for lang in ("ru", "zh"):
                self.assertIn(f"chip.{kind}", keys(lang))

    def test_every_hint_kind_has_a_sentence(self):
        english = keys("en")
        for kind in HINT_TEMPLATES:
            self.assertIn(f"hint.{kind}", english)
            for lang in ("ru", "zh"):
                self.assertIn(f"hint.{kind}", keys(lang))

    def test_weekday_chips_can_be_named(self):
        english = keys("en")
        for day in ("monday", "tuesday", "wednesday", "thursday", "friday",
                    "saturday", "sunday"):
            self.assertIn(f"weekday.{day}", english)

    def test_type_values_are_words_not_kinds(self):
        # "type: image" in the Russian interface was the bug this covers.
        english = keys("en")
        for _pattern, _kind, value in TYPE_RULES:
            self.assertIn(f"typeVal.{value}", english)
            for lang in ("ru", "zh"):
                self.assertIn(f"typeVal.{value}", keys(lang))

    def test_placeholders_match_the_values_the_parser_sends(self):
        # A chip whose template takes no value must not print "{value}" at the
        # user, and one that does must not silently drop the number.
        source = I18N.read_text(encoding="utf-8")
        for lang in LANGS:
            block = _block(source, lang)
            for kind, template in CHIP_TEMPLATES.items():
                row = re.search(rf'"chip\.{kind}": "([^"]*)"', block)
                self.assertIsNotNone(row, f"{lang}: no chip.{kind}")
                wants = "{value}" in template
                has = "{value}" in row.group(1)
                self.assertEqual(wants, has, f"{lang}: chip.{kind} placeholders")


class OnboardingTests(unittest.TestCase):
    def test_entering_a_screen_never_marks_onboarding_done(self):
        source = (WEB / "minimal-screens.js").read_text(encoding="utf-8")
        for name in ("hideScreens", "showScreen"):
            start = source.index(f"function {name}(")
            depth = 0
            for i in range(source.index("{", start), len(source)):
                if source[i] == "{":
                    depth += 1
                elif source[i] == "}":
                    depth -= 1
                    if depth == 0:
                        body = source[start:i + 1]
                        break
            self.assertNotIn("onboarded", body, f"{name} must not finish onboarding")

    def test_finishing_onboarding_persists_the_flag_and_tells_the_server(self):
        source = (WEB / "minimal-screens.js").read_text(encoding="utf-8")
        start = source.index("function finishOnboarding(")
        chunk = source[start:start + 400]
        self.assertIn('autofind.minimal.onboarded", "1"', chunk)
        self.assertIn('/api/onboarding/done', chunk)

    def test_a_stale_local_flag_cannot_hide_the_first_run_screen(self):
        source = (WEB / "minimal-screens.js").read_text(encoding="utf-8")
        self.assertIn('api("/api/onboarding").then(', source)
        self.assertIn("state.first_run && onboarded", source)


if __name__ == "__main__":
    unittest.main()
