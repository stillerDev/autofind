"""The privacy filter's coverage: the paths people actually keep secrets in.

Every case here is a real location from a real Windows or Linux install. The
point is not "does a glob match" but "would a full-disk scan have swallowed a
password store, a mailbox or an accounting base".
"""

from __future__ import annotations

import unittest

from core.privacy import CATEGORIES, DEFAULT_CATEGORIES, match_reason

WIN = "C:/Users/me/"


class RefusedTests(unittest.TestCase):
    def assertRefused(self, path: str, category: str | None = None) -> None:
        reason = match_reason(path)
        self.assertIsNotNone(reason, f"{path} would have been indexed")
        if category:
            self.assertIn(category, DEFAULT_CATEGORIES)

    def test_mail_stores(self):
        for path in (
            WIN + "AppData/Local/Thunderbird/Profiles/x1/Mail/Inbox",
            WIN + "AppData/Roaming/Thunderbird/Profiles/x1/prefs.js",
            WIN + "Documents/Outlook Files/archive.pst",
            WIN + "Documents/Outlook Files/offline.ost",
            WIN + "Documents/mail/2019.mbox",
            WIN + "AppData/Local/Comms/Unistore/index.db",
        ):
            self.assertRefused(path, "mail")

    def test_a_single_saved_message_stays_searchable(self):
        # Deliberate: one exported .eml is something a person saved to find
        # again, and the mailbox it came from is still refused.
        self.assertIsNone(match_reason(WIN + "Downloads/letter.eml"))

    def test_browsers_beyond_chrome_firefox_edge(self):
        for path in (
            WIN + "AppData/Local/BraveSoftware/Brave-Browser/User Data/Default/Login Data",
            WIN + "AppData/Roaming/Opera Software/Opera Stable/History",
            WIN + "AppData/Roaming/Vivaldi/User Data/Default/Cookies",
            WIN + "AppData/Local/Vivaldi/User Data/Default/Cookies",
            WIN + "AppData/Local/Yandex/YandexBrowser/User Data/Default/Login Data",
            WIN + "AppData/Local/Chromium/User Data/Default/Web Data",
            "/home/me/.config/bravesoftware/brave-browser/Default/Cookies",
            "/home/me/.config/yandex-browser/Default/Login Data",
        ):
            self.assertRefused(path, "browser")

    def test_clipboard_managers(self):
        for path in (
            WIN + "AppData/Roaming/Ditto/Ditto.db",
            WIN + "AppData/Roaming/CopyQ/copyq.conf",
            WIN + "AppData/Roaming/ClipboardFusion/items.db",
        ):
            self.assertRefused(path, "clipboard")

    def test_tool_credentials(self):
        for path in (
            WIN + ".netrc",
            WIN + ".npmrc",
            WIN + ".pgpass",
            WIN + ".my.cnf",
            WIN + "vpn/office.ovpn",
            WIN + "Desktop/server.rdp",
            WIN + ".docker/config.json",
            WIN + "AppData/Roaming/Microsoft/Protect/S-1-5-21-1",
        ):
            self.assertRefused(path, "secrets")

    def test_database_dumps(self):
        for path in (
            WIN + "backup/prod_dump.sql",
            WIN + "backup/db.sql.gz",
            WIN + "backup/site.dump",
        ):
            self.assertRefused(path, "databases")

    def test_one_c_and_bitrix(self):
        for path in (
            "D:/1C/bases/accounting.1cd",
            "D:/1C/backup/accounting.dt",
            WIN + "Bitrix/backup/site.tar",
        ):
            self.assertRefused(path, "business")


class KeptTests(unittest.TestCase):
    def test_ordinary_files_survive(self):
        for path in (
            WIN + "Documents/report.docx",
            WIN + "Pictures/screenshot.png",
            WIN + "code/app/main.py",
            WIN + "code/db/schema.sql",       # a schema is source code
            WIN + "code/blender/secrets.py",  # a stdlib module, not a secret
            WIN + "Downloads/installer.exe",
        ):
            self.assertIsNone(match_reason(path), f"{path} was wrongly refused")

    def test_a_category_can_be_switched_off(self):
        path = WIN + "Documents/Outlook Files/archive.pst"
        self.assertIsNotNone(match_reason(path))
        off = frozenset(DEFAULT_CATEGORIES - {"mail"})
        self.assertIsNone(match_reason(path, off))

    def test_turning_every_category_off_indexes_everything(self):
        path = WIN + "AppData/Local/Google/Chrome/User Data/Default/Cookies"
        self.assertIsNone(match_reason(path, frozenset()))


class GlobShapeTests(unittest.TestCase):
    def test_an_interior_wildcard_is_not_read_as_a_suffix(self):
        # `*dump*.sql` used to be compiled as "ends with *dump*.sql", which
        # matches nothing: the pattern looked present and enforced nothing.
        self.assertIsNotNone(match_reason(WIN + "backup/nightly_dump.sql"))
        self.assertIsNotNone(match_reason(WIN + "backup/dump_2026.sql"))
        self.assertIsNone(match_reason(WIN + "backup/schema.sql"))

    def test_every_category_has_a_label(self):
        ids = {category.id for category in CATEGORIES}
        self.assertEqual(ids, set(DEFAULT_CATEGORIES))


if __name__ == "__main__":
    unittest.main()
