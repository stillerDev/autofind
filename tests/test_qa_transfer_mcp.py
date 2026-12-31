import argparse
import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from core import api, applock, cli, transfer
from core.config import IndexConfig
from core.mcp import McpServer
from tests.test_transfer import _build_index


class TransferSafetyTests(unittest.TestCase):
    def test_export_cannot_overwrite_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build_index(tmp)
            before = db.read_bytes()
            with self.assertRaises(ValueError):
                transfer.export_index(db, db)
            self.assertEqual(db.read_bytes(), before)
            for suffix in ('-wal', '-shm', '-journal'):
                with self.assertRaises(ValueError):
                    transfer.export_index(db, Path(str(db) + suffix))

    def test_extraction_failure_keeps_previous_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build_index(tmp)
            archive = Path(tmp) / 'backup.zip'
            transfer.export_index(db, archive)
            home = Path(tmp) / 'restore'
            home.mkdir()
            existing = home / 'index.db'
            existing.write_bytes(b'old index')
            with patch.object(zipfile.ZipFile, 'extract', side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    transfer.import_index(archive, home, force=True)
            self.assertEqual(existing.read_bytes(), b'old index')

    def test_valid_hash_is_not_valid_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build_index(tmp)
            archive = Path(tmp) / 'backup.zip'
            transfer.export_index(db, archive)
            with zipfile.ZipFile(archive) as zf:
                entries = {name: zf.read(name) for name in zf.namelist()}
            entries['index.db'] = b'not SQLite'
            manifest = json.loads(entries['manifest.json'])
            manifest['entries']['index.db'] = hashlib.sha256(entries['index.db']).hexdigest()
            entries['manifest.json'] = json.dumps(manifest).encode()
            with zipfile.ZipFile(archive, 'w') as zf:
                for name, data in entries.items():
                    zf.writestr(name, data)
            home = Path(tmp) / 'restore'
            home.mkdir()
            existing = home / 'index.db'
            existing.write_bytes(b'old index')
            with self.assertRaises(ValueError):
                transfer.import_index(archive, home, force=True)
            self.assertEqual(existing.read_bytes(), b'old index')

    def test_native_backend_holds_profile_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = IndexConfig(home=Path(tmp))
            with patch.object(api, '_serve_locked') as serve:
                def check_lock(*args):
                    self.assertTrue(applock.is_running(config.home))
                serve.side_effect = check_lock
                api.serve(config.db_path, config)
                self.assertFalse(applock.is_running(config.home))

    def test_cli_restore_refuses_running_desktop(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build_index(tmp)
            archive = Path(tmp) / 'backup.zip'
            transfer.export_index(db, archive)
            config = IndexConfig(home=Path(tmp) / 'home')
            lock = applock.try_acquire(config.home)
            self.assertIsNotNone(lock)
            try:
                with patch('core.transfer.import_index') as restore:
                    result = cli._cmd_restore(argparse.Namespace(archive=str(archive), force=True, json=False), config)
                    self.assertEqual(result, 1)
                    restore.assert_not_called()
            finally:
                applock.release(lock)

    def test_repeated_import_preserves_previous_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build_index(tmp)
            archive = Path(tmp) / 'backup.zip'
            transfer.export_index(db, archive)
            home = Path(tmp) / 'restore'
            home.mkdir()
            existing = home / 'index.db'
            existing.write_bytes(b'first index')
            transfer.import_index(archive, home, force=True)
            existing.write_bytes(b'second index')
            transfer.import_index(archive, home, force=True)
            self.assertEqual((home / 'import-backup' / 'index.db').read_bytes(), b'first index')
            self.assertIn(b'second index', [p.read_bytes() for p in home.glob('import-backup-*/index.db')])


class McpValidationTests(unittest.TestCase):
    def setUp(self):
        self.server = McpServer(Path('missing.db'), IndexConfig())

    def test_invalid_request_and_parameters(self):
        for entry in (None, 42, [], {}, {'method': []}):
            with self.subTest(entry=entry):
                self.assertEqual(self.server.handle(entry)['error']['code'], -32600)
        self.assertEqual(self.server.handle({'id': 5, 'method': 'initialize', 'params': ['x']})['error']['code'], -32602)

    def test_explicit_null_id_is_a_request(self):
        response = self.server.handle({'jsonrpc': '2.0', 'method': 'unknown', 'id': None})
        self.assertEqual(response['error']['code'], -32601)

    def test_notification_has_no_response(self):
        self.assertIsNone(self.server.handle({'jsonrpc': '2.0', 'method': 'ping'}))

    def test_malformed_tool_name(self):
        result = self.server.handle({'id': 3, 'method': 'tools/call', 'params': {'name': []}})
        self.assertTrue(result['result']['isError'])
