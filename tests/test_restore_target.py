"""An explicit restore path must never silently select another database."""
from core import cli, transfer
from core.embed import HashingEmbedder
from core.store import Store


def index(db, marker):
    embed = HashingEmbedder()
    with Store(db, embed.name, embed.dim) as store:
        fid = store.upsert_file(str(db.parent / (marker + ".txt")), 30, 1, "ab" * 32, "text")
        store.replace_chunks(fid, marker)
        store.commit()


def test_restore_refuses_unrelated_db_override(tmp_path, monkeypatch, capsys):
    source = tmp_path / "source" / "index.db"
    index(source, "source archive")
    archive = tmp_path / "restore.zip"
    transfer.export_index(source, archive)

    home = tmp_path / "home"
    default = home / "index.db"
    custom = tmp_path / "other" / "custom.db"
    index(default, "keep old profile")
    index(custom, "keep unrelated database")
    old_default, old_custom = default.read_bytes(), custom.read_bytes()
    monkeypatch.setenv("AUTOFIND_HOME", str(home))

    result = cli.main(["--db", str(custom), "restore", "--from", str(archive), "--force"])
    assert (result, default.read_bytes() == old_default, custom.read_bytes() == old_custom) == (2, True, True)
    assert "--db" in capsys.readouterr().err
    assert not list(home.glob("import-backup*"))

    # An explicit path equal to the current profile index is still supported;
    # normal restore and its previous-version backup behave as before.
    result = cli.main(["--db", str(default), "restore", "--from", str(archive), "--force"])
    assert result == 0
    assert (home / "import-backup" / "index.db").read_bytes() == old_default
    assert custom.read_bytes() == old_custom
    embed = HashingEmbedder()
    with Store(default, embed.name, embed.dim, readonly=True) as store:
        row = store.conn.execute("SELECT id FROM files").fetchone()
        assert store.file_text(row["id"]) == "source archive"
