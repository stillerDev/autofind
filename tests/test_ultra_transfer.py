import json
import sqlite3
import zipfile

import pytest

from core import transfer
from core.embed import HashingEmbedder
from core.store import SCHEMA_VERSION, Store


def make_index(db, tmp_path):
    e = HashingEmbedder()
    with Store(db, e.name, e.dim) as s:
        s.upsert_file(str(tmp_path / "synthetic.txt"), 1, 1, "data", "text")


def mutate_manifest(archive, mutate):
    with zipfile.ZipFile(archive) as z:
        data = {name: z.read(name) for name in z.namelist()}
    manifest = json.loads(data["manifest.json"])
    mutate(manifest)
    data["manifest.json"] = json.dumps(manifest).encode()
    with zipfile.ZipFile(archive, "w") as z:
        for name, value in data.items():
            z.writestr(name, value)


def test_future_database_header_cannot_bypass_manifest_schema_check(tmp_path):
    db = tmp_path / "source.db"
    make_index(db, tmp_path)
    conn = sqlite3.connect(db)
    try:
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    finally:
        conn.close()
    archive = tmp_path / "wrong.zip"
    transfer.export_index(db, archive)
    mutate_manifest(archive, lambda m: m.update(schema=SCHEMA_VERSION))
    home = tmp_path / "home"
    home.mkdir()
    current = home / "index.db"
    make_index(current, tmp_path)
    prior = current.read_bytes()
    with pytest.raises(ValueError, match="schema"):
        transfer.import_index(archive, home, force=True)
    assert current.read_bytes() == prior
    assert not list(home.glob("import-backup*"))


@pytest.mark.parametrize(
    "field,value", [("sealed", True), ("files", 999), ("chunks", 999), ("dim", 999)]
)
def test_forged_manifest_metadata_cannot_replace_index(tmp_path, field, value):
    db = tmp_path / "source.db"
    make_index(db, tmp_path)
    archive = tmp_path / "wrong.zip"
    transfer.export_index(db, archive)
    mutate_manifest(archive, lambda m: m.update({field: value}))
    home = tmp_path / "home"
    home.mkdir()
    current = home / "index.db"
    make_index(current, tmp_path)
    prior = current.read_bytes()
    with pytest.raises(ValueError, match=field):
        transfer.import_index(archive, home, force=True)
    assert current.read_bytes() == prior and not list(home.glob("import-backup*"))


def test_open_future_schema_refuses_before_mutation(tmp_path):
    db = tmp_path / "source.db"
    make_index(db, tmp_path)
    conn = sqlite3.connect(db)
    try:
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    finally:
        conn.close()
    prior = db.read_bytes()
    e = HashingEmbedder()
    for readonly in (True, False):
        with pytest.raises(ValueError, match="newer AutoFind"):
            with Store(db, e.name, e.dim, readonly=readonly):
                pass
        assert db.read_bytes() == prior
