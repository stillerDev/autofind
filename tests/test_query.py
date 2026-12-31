"""Query grammar and intent compilation."""

from __future__ import annotations

import time
import unittest

from core.query import parse, understand

DAY = 86_400.0


class LexerTests(unittest.TestCase):
    def test_windows_path_keeps_backslashes(self):
        query = parse(r'in:"C:\Users\me\My Docs" отчёт')
        self.assertEqual(query.in_paths, [r"C:\Users\me\My Docs"])
        self.assertEqual([term.text for term in query.terms], ["отчёт"])

    def test_regex_keeps_backslash_class(self):
        query = parse(r're:"\d+"')
        self.assertEqual(query.regexes, [r"\d+"])

    def test_explicit_chips_keep_exact_original_source_including_quotes_and_negation(self):
        raw = r'in:"C:\Two Spaces" -name:"draft copy" -node_modules re:"\d+" -"old draft"'
        expected = [r'in:"C:\Two Spaces"', '-name:"draft copy"', "-node_modules",
                    r're:"\d+"', '-"old draft"']
        self.assertEqual([chip.source for chip in parse(raw).chips], expected)

    def test_phrase_is_one_term(self):
        query = parse('"exact phrase"')
        self.assertEqual(len(query.terms), 1)
        self.assertTrue(query.terms[0].phrase)
        self.assertEqual(query.terms[0].text, "exact phrase")

    def test_negation_goes_to_exclusions(self):
        query = parse("-node_modules docker")
        self.assertEqual(query.not_paths, ["node_modules"])
        self.assertEqual(query.text, "docker")


class FilterTests(unittest.TestCase):
    def setUp(self):
        self.now = time.time()

    def test_type_resolves_to_kinds(self):
        self.assertEqual(parse("type:image").kinds, {"image"})
        self.assertEqual(parse("type:pdf").kinds, {"pdf"})
        self.assertIn(".xlsx", parse("type:sheet").exts)

    def test_unknown_type_is_read_as_extension(self):
        self.assertEqual(parse("type:md").exts, {".md"})

    def test_modified_within(self):
        query = parse("modified:<7d", self.now)
        self.assertAlmostEqual(query.modified.low, self.now - 7 * DAY, delta=5)
        self.assertIsNone(query.modified.high)
        self.assertTrue(query.modified.matches(self.now - DAY))
        self.assertFalse(query.modified.matches(self.now - 30 * DAY))

    def test_modified_older_than(self):
        query = parse("modified:>30d", self.now)
        self.assertAlmostEqual(query.modified.high, self.now - 30 * DAY, delta=5)
        self.assertTrue(query.modified.matches(self.now - 40 * DAY))

    def test_modified_between(self):
        query = parse("modified:7d..30d", self.now)
        self.assertTrue(query.modified.matches(self.now - 10 * DAY))
        self.assertFalse(query.modified.matches(self.now - DAY))

    def test_size_range(self):
        query = parse("size:>2mb")
        self.assertAlmostEqual(query.size.low, 2 * 1024 * 1024, delta=1)
        self.assertTrue(query.size.matches(3 * 1024 * 1024))
        self.assertFalse(query.size.matches(1024))

    def test_size_accepts_russian_units(self):
        query = parse("size:>2мб")
        self.assertAlmostEqual(query.size.low, 2 * 1024 * 1024, delta=1)

    def test_lang_maps_to_extensions(self):
        self.assertEqual(parse("lang:python").exts, {".py", ".pyi"})

    def test_unknown_key_stays_a_term(self):
        query = parse("weird:value")
        self.assertEqual(query.text, "weird:value")
        self.assertFalse(query.has_filters)

    def test_field_terms_are_split(self):
        query = parse("name:Cargo content:workspace")
        self.assertEqual(query.names, ["Cargo"])
        self.assertEqual(query.contents, ["workspace"])
        self.assertEqual(query.text, "")

    def test_matches_applies_every_filter(self):
        query = parse(r'type:code ext:.py in:"C:\src" -test')
        now = time.time()
        self.assertTrue(query.matches(r"C:\src\app\main.py", "code", 100, now))
        self.assertFalse(query.matches(r"C:\src\app\main.py", "text", 100, now))
        self.assertFalse(query.matches(r"C:\src\test\main.py", "code", 100, now))
        self.assertFalse(query.matches(r"D:\src\main.py", "code", 100, now))
        self.assertFalse(query.matches(r"C:\src\main.js", "code", 100, now))


    def test_absolute_modified_day_and_directions_do_not_depend_on_now(self):
        from datetime import datetime

        start = datetime(2026,1,10).timestamp()
        end = datetime(2026,1,11).timestamp()
        before = datetime(2026,1,9,23,59).timestamp()
        during = datetime(2026,1,10,12).timestamp()
        after = datetime(2026,1,11,12).timestamp()
        for now in (datetime(2026,1,20).timestamp(),datetime(2026,2,20).timestamp()):
            exact = parse("modified:2026-01-10",now).modified
            self.assertIsNotNone(exact)
            self.assertTrue(exact.matches(during))
            self.assertTrue(exact.matches(start))
            self.assertFalse(exact.matches(before))
            self.assertFalse(exact.matches(end))
            newer = parse("modified:>=2026-01-10",now).modified
            self.assertTrue(newer.matches(during))
            self.assertTrue(newer.matches(after))
            self.assertFalse(newer.matches(before))
            older = parse("modified:<2026-01-10",now).modified
            self.assertTrue(older.matches(before))
            self.assertFalse(older.matches(start))
            self.assertFalse(older.matches(during))
            strict_newer = parse("modified:>2026-01-10",now).modified
            through = parse("modified:<=2026-01-10",now).modified
            self.assertFalse(strict_newer.matches(during))
            self.assertTrue(strict_newer.matches(end))
            self.assertTrue(through.matches(during))
            self.assertFalse(through.matches(end))


    def test_absolute_modified_bounds_follow_23_and_25_hour_local_days(self):
        from datetime import datetime
        from unittest.mock import patch
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            eastern = ZoneInfo("America/New_York")
        except ZoneInfoNotFoundError:
            self.skipTest("IANA timezone database unavailable")

        class EasternDateTime(datetime):
            # Inject local-wall-clock semantics without changing the OS timezone.
            def timestamp(self):
                return datetime(self.year, self.month, self.day, self.hour,
                                self.minute, self.second, self.microsecond,
                                tzinfo=eastern).timestamp()

        for iso, hours in (("2026-03-08",23),("2026-11-01",25)):
            with self.subTest(iso=iso), patch("core.query.datetime", EasternDateTime):
                window = parse("modified:"+iso,self.now).modified
                start = datetime.fromisoformat(iso).replace(tzinfo=eastern).timestamp()
                end = start + hours*3600
                self.assertAlmostEqual(window.low,start)
                self.assertAlmostEqual(window.high,end,delta=0.001)
                self.assertTrue(window.matches(end-1))
                self.assertFalse(window.matches(end))

    def test_invalid_absolute_dates_do_not_become_a_filter(self):
        for value in ("2025-02-29",">=2026-02-31","2026-00-01"):
            query = parse("modified:"+value,self.now)
            self.assertIsNone(query.modified)
            self.assertTrue(query.hints)


class IntentTests(unittest.TestCase):
    def setUp(self):
        self.now = time.time()

    def test_screenshots_last_week(self):
        query = understand("скриншоты за прошлую неделю", self.now)
        self.assertEqual(query.kinds, {"image"})
        self.assertIsNotNone(query.modified)
        self.assertAlmostEqual(query.modified.low, self.now - 7 * DAY, delta=60)
        self.assertEqual(query.text, "")
        self.assertEqual(len(query.chips), 2)

    def test_english_screenshots_last_week(self):
        query = understand("screenshots from last week", self.now)
        self.assertEqual(query.kinds, {"image"})
        self.assertIsNotNone(query.modified)

    def test_biggest_files_sorts_by_size(self):
        # Kensaku semantics: «biggest files» is a sort, not a size threshold.
        query = understand("самые большие файлы", self.now)
        self.assertEqual(query.sort, "largest")
        self.assertIsNone(query.size)

    def test_days_ago(self):
        query = understand("3 дня назад ошибка", self.now)
        self.assertAlmostEqual(query.modified.low, self.now - 4 * DAY, delta=60)
        self.assertAlmostEqual(query.modified.high, self.now - 3 * DAY, delta=60)
        self.assertEqual(query.text, "ошибка")

    def test_explicit_filter_disables_intent(self):
        query = understand("type:image скриншоты за неделю", self.now)
        self.assertEqual(query.kinds, {"image"})
        self.assertIn("скриншоты", query.text)
        self.assertEqual(query.chips[0].kind, "type")

    def test_plain_query_is_untouched(self):
        query = understand("смета на ремонт", self.now)
        self.assertEqual(query.text, "смета на ремонт")
        self.assertFalse(query.has_filters)
        self.assertEqual(query.chips, [])

    def test_chip_keeps_source_words(self):
        query = understand("отчёт за прошлый месяц", self.now)
        sources = [chip.source for chip in query.chips]
        self.assertTrue(any("месяц" in source for source in sources))
        self.assertEqual(query.text, "отчёт")


    def test_intent_does_not_consume_quoted_literal_words(self):
        query = understand('"oldest photos yesterday files"', self.now)
        self.assertIsNone(query.modified)
        self.assertIsNone(query.sort)
        self.assertEqual(query.kinds, set())
        self.assertEqual([(term.text,term.phrase) for term in query.terms],
                         [("oldest photos yesterday files",True)])

    def test_intent_compiles_only_unquoted_phrase_and_preserves_literal_spacing(self):
        query = understand('"oldest  photos" yesterday', self.now)
        self.assertIsNotNone(query.modified)
        self.assertIsNone(query.sort)
        self.assertEqual(query.kinds, set())
        self.assertEqual([(term.text,term.phrase) for term in query.terms],[("oldest  photos",True)])

    def test_intent_preserves_negated_words_and_phrases(self):
        query = understand('-"last week" -yesterday photos', self.now)
        self.assertIsNone(query.modified)
        self.assertEqual(query.kinds, {"image"})
        self.assertIn("last week",query.not_contents)
        self.assertIn("yesterday",query.not_contents)


    def test_multiple_literals_and_existing_marker_character_are_restored(self):
        raw = '\ue000 "yesterday \\"quoted\\"" -"oldest" "photos" today'
        query = understand(raw, self.now)
        self.assertIsNotNone(query.modified)
        self.assertIsNone(query.sort)
        self.assertEqual(query.kinds,set())
        self.assertEqual([term.text for term in query.terms],["\ue000",'yesterday "quoted"',"photos"])
        self.assertIn("oldest",query.not_contents)


    def test_intent_preserves_filename_and_path_queries(self):
        for name in ("invoice-2026-01-10.pdf", "yesterday-notes", "notes/photos.txt", "./photos"):
            with self.subTest(name=name):
                query = understand(name,self.now)
                self.assertEqual(query.text,name)
                self.assertFalse(query.has_filters)
                self.assertIsNone(query.sort)
        query = understand("report.pdf yesterday",self.now)
        self.assertEqual(query.text,"report.pdf")
        self.assertEqual(query.kinds,set())
        self.assertIsNotNone(query.modified)

    def test_intent_still_parses_decimal_size_phrase(self):
        query = understand("files larger than 10.5 mb",self.now)
        self.assertIsNotNone(query.size)
        self.assertAlmostEqual(query.size.low, 10.5 * 1048576)


    def test_existing_fixed_width_intent_marker_is_not_replaced(self):
        marker = "\ue000" + "\ue010" * 8 + "\ue001"
        query = understand(marker + ' "photos" yesterday',self.now)
        self.assertEqual([term.text for term in query.terms],[marker,"photos"])
        self.assertIsNotNone(query.modified)

    def test_attached_decimal_size_intent_still_works(self):
        query = understand("files larger than 10.5mb",self.now)
        self.assertIsNotNone(query.size)
        self.assertAlmostEqual(query.size.low, 10.5 * 1048576)


if __name__ == "__main__":
    unittest.main()
