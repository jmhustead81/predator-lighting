"""Exercise the Windows tray without showing a menu or starting the controller."""

from pathlib import Path
from queue import Queue
import unittest
from unittest.mock import patch

import win32con as wc
import win32gui as gui

from src.windows_tray import TrayIcon


class TrayTests(unittest.TestCase):
    def setUp(self):
        self.events = Queue()
        notify = patch.object(gui, "Shell_NotifyIcon")
        self.notify = notify.start()
        self.addCleanup(notify.stop)

    def create(self, name="predator_lighting.ico"):
        tray = TrayIcon(Path(__file__).resolve().parents[1] / "src" / name, self.events)
        self.addCleanup(tray.stop)
        return tray

    def test_bundled_icon_and_clicks(self):
        tray = self.create()
        self.assertTrue(tray.icon)
        self.assertEqual(self.events.get_nowait(), "ready")
        gui.SendMessage(tray.window, tray.CALLBACK, 1, wc.WM_LBUTTONUP)
        self.assertEqual(self.events.get_nowait(), "show")
        with patch.object(gui, "SetForegroundWindow"), patch.object(
            gui, "TrackPopupMenu", side_effect=[1, 2, 0]
        ):
            for _ in range(3):
                gui.SendMessage(tray.window, tray.CALLBACK, 1, wc.WM_RBUTTONUP)
        self.assertEqual(self.events.get_nowait(), "show")
        self.assertEqual(self.events.get_nowait(), "exit")
        self.assertTrue(self.events.empty())

    def test_fallback_and_explorer_restart(self):
        self.notify.side_effect = [gui.error(1, "Shell_NotifyIcon", "Unavailable"), None, None]
        tray = self.create("missing.ico")
        self.assertEqual(self.events.get_nowait(), "unavailable")
        gui.SendMessage(tray.window, gui.RegisterWindowMessage("TaskbarCreated"), 0, 0)
        self.assertEqual(self.events.get_nowait(), "ready")
