"""Per-directory privacy deductions must not change exclusions or their explanations."""
from __future__ import annotations

import fnmatch
import os

import pytest

from core import privacy
from core.scanner import iter_entries


def reference(path, active):
    # Independent ordered oracle for the shipped category data.
    rules = [r for r in privacy.CATEGORIES if active is None or r.id in active]
    text = str(path).lower().replace("\\", "/")
    parts = [piece for piece in text.split("/") if piece]
    if not parts:
        return None
    for part in parts[:-1]:
        if any(part in rule.dirs for rule in rules):
            return f"directory '{part}'"
    name = parts[-1]
    dot = name.rfind(".")
    for rule in rules:
        for pat in rule.files:
            if pat in privacy.BROAD_NAME_GLOBS and dot > 0 and name[dot:] in privacy.CODE_SUFFIXES:
                continue
            if fnmatch.fnmatchcase(name, pat):
                return f"filename matches '{pat}'"
    for rule in rules:
        for fragment in rule.fragments:
            if fragment in text:
                return f"path contains '{fragment}'"
    return None


@pytest.mark.parametrize("cats", [None, set(), *({cat.id} for cat in privacy.CATEGORIES)])
def test_child_reason_and_rule_precedence(cats):
    dirs = ["C:/USERS/ME", "C:", "", "/", "//share/Box", "relative/name", "ending\\",
            "C:/users/Secrets/mail", "C:/AppData/Roaming/.Docker",
            "/Private Keys/Secrets", "some/dir//.config", "parent.with.dots"]
    names = ["work.txt", "secret.py", "password.txt", "wallet.dat", ".netrc", "A.SQL.GZ",
             "password.seed.phrase.mbox", "report.password.txt", "sample_dump1.sql",
             "clipboard.db", "clipboard-history.db", "my-clipboard.db", "clipboard.md",
             "config.json.bak", "USER DATA", "prefs.db", "Straße.TXT", "lower\\part\\s",
             "sub\\credentials\\hello.txt", "real\nfile.py", ""]
    # Each shipped substring: match inside parent, across boundary, and at suffix of basename.
    for fragment in privacy.SENSITIVE_FRAGMENTS:
        dirs.extend(("root/" + fragment + "/under", "root/prefix" + fragment.rpartition("/")[0]))
        names.append(fragment.rsplit("/", 1)[-1] + "-suffix")
    for d in dirs:
        match = privacy.child_privacy_matcher(d, cats)
        for name in names:
            path = os.path.join(d, name)
            assert match(name) == reference(path, cats) == privacy.match_reason(path, cats), (d, name)


def test_scanner_reports_same_reasons_for_refused_files(tmp_path):
    folder = tmp_path / "Documents"
    folder.mkdir()
    for name in ("ordinary.txt", "vault.kdbx", "password-backup.sql.gz", "secrets.py", "wallet.dat"):
        (folder / name).write_bytes(b"synthetic content only " * 4)
    notices = []
    entries = list(iter_entries([folder], skipped=notices))
    assert {os.path.basename(e.path) for e in entries} == {"ordinary.txt", "secrets.py"}
    assert sorted(notices) == sorted(
        (str(p), reason) for p in folder.iterdir() if (reason := reference(p, None))
    )

def test_declared_clipboard_glob_is_applied_before_sniffing(tmp_path, monkeypatch):
    from core import scanner

    names = ("Clipboard-History.DB", "clipboard.db", "my-clipboard.db", "clipboard-notes.txt")
    for name in names:
        (tmp_path / name).write_bytes(b"synthetic clipboard fixture " * 3)
    assert "clipboard*.db" in privacy.describe()["sensitive_files"]
    probed = []
    sniff = scanner._is_probably_text

    def track(path):
        probed.append(os.path.basename(path).lower())
        return sniff(path)

    monkeypatch.setattr(scanner, "_is_probably_text", track)
    skipped = []
    found = list(iter_entries([tmp_path], categories={"clipboard"}, skipped=skipped))
    assert {os.path.basename(e.path) for e in found} == set(names[2:])
    assert {os.path.basename(path): reason for path, reason in skipped} == dict.fromkeys(names[:2], "filename matches 'clipboard*.db'")
    assert probed == ["my-clipboard.db"]
    assert {os.path.basename(e.path) for e in iter_entries([tmp_path], categories=set())} == set(names)
