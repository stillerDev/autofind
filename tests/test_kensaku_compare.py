from __future__ import annotations

import json
import os
import threading
from urllib.request import urlopen

from core import api, kensaku_compare
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store


def make_cli(path, *, recognized=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        data = bytearray(64)
        data[:2] = b'MZ'
        data[60:64] = (64).to_bytes(4, 'little')
        data.extend(b'PE\x00\x00')
    else:
        data = bytearray(b'\x7fELF')
    if recognized:
        data.extend(b'KENSAKU_DATA_DIR\x00kensaku-cli')
    path.write_bytes(data)
    path.chmod(0o755)
    return path


def test_verification_rejects_placeholder_and_unrelated_binary(tmp_path, monkeypatch):
    monkeypatch.setattr(kensaku_compare.shutil, 'which', lambda _: None)
    monkeypatch.setenv('APPDATA', str(tmp_path))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.setenv('ProgramFiles', str(tmp_path))
    monkeypatch.setenv('ProgramFiles(x86)', str(tmp_path))
    path = tmp_path / 'Kensaku' / 'kensaku-cli.exe'
    monkeypatch.setenv('KENSAKU_CLI', str(path))
    path.parent.mkdir()
    path.write_bytes(b'placeholder')
    assert kensaku_compare._cli_candidates() == []
    make_cli(path, recognized=False)
    assert kensaku_compare._cli_candidates() == []
    make_cli(path)
    assert kensaku_compare._cli_candidates() == [path.resolve()]


def test_old_workspace_is_not_installation_without_explicit_configuration(tmp_path, monkeypatch):
    monkeypatch.setattr(kensaku_compare.shutil, 'which', lambda _: None)
    monkeypatch.setenv('APPDATA', str(tmp_path))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.setenv('ProgramFiles', str(tmp_path))
    monkeypatch.setenv('ProgramFiles(x86)', str(tmp_path))
    monkeypatch.delenv('KENSAKU_CLI', raising=False)
    path = make_cli(tmp_path / 'Documents' / 'Project' / '2026-01-01' / 'Thread' / 'work' /
                    'kensaku' / 'cli' / 'target' / 'release' / 'kensaku-cli.exe')
    assert kensaku_compare._cli_candidates() == []
    monkeypatch.setenv('KENSAKU_CLI', str(path))
    assert kensaku_compare._cli_candidates() == [path.resolve()]


def test_actual_http_status_presence_and_readiness(tmp_path, monkeypatch):
    monkeypatch.setattr(kensaku_compare.shutil, 'which', lambda _: None)
    monkeypatch.setenv('APPDATA', str(tmp_path))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.setenv('ProgramFiles', str(tmp_path))
    monkeypatch.setenv('ProgramFiles(x86)', str(tmp_path))
    cli = tmp_path / 'Kensaku' / 'kensaku-cli.exe'
    monkeypatch.setenv('KENSAKU_CLI', str(cli))
    data = tmp_path / 'KensakuData'
    monkeypatch.setenv('KENSAKU_DATA_DIR', str(data))
    (data / 'index').mkdir(parents=True)
    # AutoFind-style DB / empty index are not another product's index manifest.
    (data / 'index.db').write_bytes(b'SQLite format 3\x00')
    cfg = IndexConfig(home=tmp_path / 'autofind')
    cfg.ensure_home()
    e = HashingEmbedder()
    with Store(cfg.db_path, e.name, e.dim):
        pass
    server, base = api.start_server(cfg.db_path, cfg, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    def status():
        with urlopen(base + 'api/compare/kensaku/status', timeout=10) as response:
            return json.loads(response.read())
    try:
        assert status() == {'installed': False, 'available': False, 'running': False, 'reason': 'cli_not_found'}
        make_cli(cli)
        assert status() == {'installed': True, 'available': False, 'running': False, 'reason': 'index_not_found'}
        (data / 'index' / 'meta.json').write_text('{}', encoding='utf8')
        assert status()['available'] is False
        (data / 'index' / 'meta.json').write_text(json.dumps({'schema': [{'name': 'path', 'type': 'text'}], 'segments': []}), encoding='utf8')
        assert status() == {'installed': True, 'available': True, 'running': False, 'reason': None}
        cli.unlink()
        assert status()['installed'] is False
    finally:
        server.server_close()
        thread.join(5)
