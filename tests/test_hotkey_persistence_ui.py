"""Hotkey settings must not claim that a failed disk write was saved."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.api import Handler
from core.hotkeys import HOTKEYS_FILE, save_hotkeys


def test_failed_hotkey_persistence_raises():
    with TemporaryDirectory() as tmp:
        home = Path(tmp)
        # A directory at the settings filename reliably denies replacement,
        # including when the tests run as an administrator.
        (home / HOTKEYS_FILE).mkdir()
        with pytest.raises(OSError):
            save_hotkeys(home, {"toggle": ["alt+space"]})
        assert list(home.iterdir()) == [home / HOTKEYS_FILE]


def test_hotkey_api_reports_failed_save():
    with TemporaryDirectory() as tmp:
        home = Path(tmp)
        (home / HOTKEYS_FILE).mkdir()
        handler = SimpleNamespace(config=SimpleNamespace(home=home), _json=Mock(), _error=Mock())
        Handler._set_hotkeys(handler, {"hotkeys": {"toggle": ["alt+space"]}})
        handler._error.assert_called_once()
        handler._json.assert_not_called()
