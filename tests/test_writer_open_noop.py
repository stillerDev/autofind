import sqlite3

from core.store import SCHEMA_VERSION, Store


def test_unchanged_writer_open_does_not_dirty_wal(tmp_path):
    p = tmp_path / 'index.db'
    with Store(p):
        pass
    hold = sqlite3.connect(p)
    try:
        hold.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        with Store(p) as s:
            assert s.conn.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
            assert s.conn.total_changes == 0
            assert hold.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone() == (0, 0, 0)
    finally:
        hold.close()


def test_open_still_repairs_stale_fts_capability_and_updates_legacy_version(tmp_path):
    p = tmp_path / 'index.db'
    with Store(p) as s:
        expected = s.get_meta('fts_delete')
        s.set_meta('fts_delete', 'invalid')
        s.commit()
        s.conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION - 1}')
    with Store(p) as s:
        assert s.get_meta('fts_delete') == expected
        assert s.conn.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
