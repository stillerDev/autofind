"""Configured close behaviour applies to the fallback native window too."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from core.app import _App, _WindowApi


def test_window_mode_native_close_quits_and_launcher_hides():
    with TemporaryDirectory() as tmp:
        app = _App("http://x/", Path(tmp), tray=True, hotkey=None)
        app.tray = Mock()
        app.hide = Mock(return_value=True)
        bridge = _WindowApi(app)
        assert bridge.set_close_mode("window")
        assert app._on_closing() is True
        app.hide.assert_not_called()
        assert bridge.set_close_mode("launcher")
        assert app._on_closing() is False
        app.hide.assert_called_once()
