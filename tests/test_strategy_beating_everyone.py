"""SPEC (from local-reports/STRATEGY_BEAT_EVERYONE.md): the hooks that make
switching to AutoFind worth one command. Written before implementation — every
test here must FAIL on the base tree.

Covers: 0.5 onboarding fast path, 1.1 MFT name-only mode, 1.2 launcher boosts,
1.3 AnyTXT format/morphology parity, 1.6 screen memory with guaranteed erase,
1.7 MCP agent memory tools, 2.1 all importers, 2.2 reproducible bench."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


class FastOnboardingTests(unittest.TestCase):
    def test_quick_roots_are_user_folders_then_background_rest(self):
        from core.onboarding import quick_roots_plan

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "Documents").mkdir()
            (home / "Downloads").mkdir()
            plan = quick_roots_plan(home)
        self.assertTrue(plan["foreground"])
        self.assertTrue(any("Documents" in root for root in plan["foreground"]))
        self.assertTrue(plan["background"])
        self.assertFalse(set(plan["foreground"]) & set(plan["background"]))

    def test_first_results_budget_is_two_minutes(self):
        from core.onboarding import FIRST_RESULTS_BUDGET_SECONDS

        self.assertLessEqual(FIRST_RESULTS_BUDGET_SECONDS, 120)


class MftInstantNameTests(unittest.TestCase):
    def test_usn_record_decodes_file_name_and_reference(self):
        from core.mft import parse_usn_record

        # Minimal USN_RECORD_V2 laid out by its own spec: Length(4), Major(2),
        # Minor(2), FileRefNumber(8), ParentRef(8), USN(8), TimeStamp(8),
        # Reason(4), SourceInfo(4), SecurityId(4), FileAttributes(4),
        # FileNameLength(2), FileNameOffset(2), then UTF-16LE name.
        import struct

        name = "Отчёт-2026.docx".encode("utf-16le")
        offset = 60
        header = struct.pack(
            "<IHHqqqqIIIIHH", offset + len(name), 2, 0, 12345, 1, 99,
            133012345670000000, 0x100, 0, 0, 0x20, len(name), offset,
        )
        record = header + name
        parsed = parse_usn_record(record)
        self.assertEqual(parsed["name"], "Отчёт-2026.docx")
        self.assertEqual(parsed["file_ref"], 12345)

    def test_instant_index_seeds_names_without_reading_content(self):
        from core.mft import seed_from_records

        records = [
            {"path": "C:\\work\\a.docx", "size": 10, "mtime": 1.0},
            {"path": "C:\\work\\b.png", "size": 20, "mtime": 2.0},
        ]
        entries = seed_from_records(records)
        self.assertEqual([e.path for e in entries], [r["path"] for r in records])


class LauncherTests(unittest.TestCase):
    def test_run_syntax_resolves_an_app_from_the_query(self):
        from core.launcher import resolve_launch

        self.assertEqual(resolve_launch("run:chrome")["target"], "chrome")
        self.assertIsNone(resolve_launch("run:")["target"])

    def test_recent_usage_boosts_ranking(self):
        from core.launcher import usage_boost

        self.assertGreater(usage_boost(10), usage_boost(1))
        self.assertEqual(usage_boost(0), 0.0)


class AnyTxtParityTests(unittest.TestCase):
    def test_ofd_fb2_and_wps_are_recognised_kinds(self):
        from core.scanner import kind_for

        self.assertEqual(kind_for("x.ofd"), "ofd")
        self.assertEqual(kind_for("book.fb2"), "fb2")
        self.assertEqual(kind_for("x.wps"), "wps")

    def test_russian_morphology_matches_different_case_form(self):
        from core.cjk import morph_variants

        variants = morph_variants("договор")
        self.assertTrue(any(v.startswith("договор") for v in variants))
        self.assertIn("договора", variants)


class ScreenMemoryTests(unittest.TestCase):
    def test_capture_is_encrypted_into_sealed_index_then_erased(self):
        from core.screen_memory import ScreenMemory

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            memory = ScreenMemory(home)
            memory.capture_text("вторник", "отпуск в Сочи")
            hits = memory.search("отпуск")
            self.assertEqual(len(hits), 1)
            self.assertTrue(memory.home.joinpath("screen-memory.db").exists())
            raw = memory.home.joinpath("screen-memory.db").read_bytes()
            self.assertNotIn(b"\xd0\xbe\xd1\x82\xd0\xbf\xd1\x83\xd1\x81\xd0\xba", raw)
            memory.erase_all()
            self.assertEqual(memory.search("отпуск"), [])

    def test_status_poll_does_not_resurrect_an_erased_key(self):
        from core.screen_memory import ScreenMemory

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            memory = ScreenMemory(home)
            memory.capture_text("пн", "секрет")
            memory.erase_all()
            poll = ScreenMemory(home, create=False)
            self.assertFalse(poll.key_path.exists())
            self.assertEqual(poll.frame_count(), 0)
            self.assertIsNone(poll._key)

    def test_erase_all_removes_the_vault_key_too(self):
        from core.screen_memory import ScreenMemory

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            memory = ScreenMemory(home)
            memory.capture_text("пн", "секрет")
            key = home / "screen-memory.key"
            self.assertTrue(key.exists())
            memory.erase_all()
            self.assertFalse(key.exists())


class AgentMemoryMcpTests(unittest.TestCase):
    def test_agent_tools_are_exposed(self):
        from core.mcp import TOOLS

        names = {tool["name"] for tool in TOOLS}
        for expected in ("open", "tag", "index_status", "find_similar_image",
                         "summarize_recent"):
            self.assertIn(expected, names)

    def test_tag_and_open_tools_work_on_indexed_paths(self):
        from core.mcp import McpServer

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "corpus"
        root.mkdir()
        target = root / "tagged_note.txt"
        target.write_text(
            "Длинная заметка для проверки тегов через протокол агента.",
            encoding="utf-8",
        )
        db = Path(tmp.name) / "index.db"
        embedder = HashingEmbedder()
        store = Store(db, embedder.name, embedder.dim)
        from core.indexer import run_index
        run_index([root], IndexConfig(home=Path(tmp.name)), store, embedder)
        store.close()
        server = McpServer(db, IndexConfig(home=Path(tmp.name)))
        tagged = server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "tag", "arguments": {"path": str(target), "tag": "важное"}},
        })
        self.assertNotIn("error", tagged)
        payload = json.loads(tagged["result"]["content"][0]["text"])
        self.assertTrue(payload["result"])
        reopened = Store(db, embedder.name, embedder.dim, readonly=True)
        row = reopened.get_file(str(target))
        self.assertIsNotNone(row)
        self.assertIn("важное", [str(tag[0]) for tag in reopened.conn.execute(
            "SELECT tag FROM tags WHERE file_id = ?", (int(row["id"]),)
        )])
        reopened.close()
        unknown = server.handle({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "open", "arguments": {"path": "C:/no/such/file.txt"}},
        })
        self.assertIn("not in the index", unknown["result"]["content"][0]["text"])
        server.close()

    def test_summarize_recent_returns_tagged_recent_hits(self):
        from core.mcp import McpServer

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with self.subTest(tmp=tmp.name):
            root = Path(tmp.name) / "corpus"
            root.mkdir()
            (root / "note.txt").write_text(
                "Заметка про отпуск в июле, длиннее минимального размера файла.",
                encoding="utf-8",
            )
            db = Path(tmp.name) / "index.db"
            embedder = HashingEmbedder()
            store = Store(db, embedder.name, embedder.dim)
            from core.indexer import run_index
            run_index([root], IndexConfig(home=Path(tmp.name)), store, embedder)
            store.close()
            server = McpServer(db, IndexConfig(home=Path(tmp.name)))
            response = server.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "summarize_recent", "arguments": {"days": 30}},
            })
            payload = json.loads(response["result"]["content"][0]["text"])
            self.assertIn("note.txt", json.dumps(payload, ensure_ascii=False))
            server.close()
            self.addCleanup(tmp.cleanup)


class ImporterCoverageTests(unittest.TestCase):
    def test_all_named_sources_are_accepted(self):
        from core.importers import SOURCES

        for name in ("everything", "anytxt", "listary", "recoll", "kensaku",
                     "copernic"):
            self.assertIn(name, SOURCES)

    def test_kensaku_and_copernic_rules_are_read(self):
        from core.importers import read_rules

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "cfg"
            cfg.write_text('{"roots": ["C:/Users/me/Docs"]}', encoding="utf-8")
            for source in ("kensaku", "copernic", "anytxt"):
                rules = read_rules(source, cfg)
                self.assertTrue(rules.roots, source)


class BenchAdapterTests(unittest.TestCase):
    def test_bench_has_adapters_for_named_competitors(self):
        from tools.bench_compare import ADAPTERS

        for name in ("everything", "anytxt", "recoll"):
            self.assertIn(name, ADAPTERS)


if __name__ == "__main__":
    unittest.main()
