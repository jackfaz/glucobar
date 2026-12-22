import sys
import tkinter as tk
import types
import unittest
from unittest import mock

from glucobar.config import DEFAULT_CONFIG


@unittest.skipUnless(sys.platform == "win32", "solo Windows")
class FollowTrayTest(unittest.TestCase):
    """L'area di notifica si allarga (una nuova icona): il valore deve spostarsi subito,
    anche se nello stesso momento cambia l'ordine delle finestre."""

    def setUp(self):
        from glucobar import taskbar
        self.taskbar = taskbar
        self.root = tk.Tk()
        self.addCleanup(self.root.destroy)
        self.root.withdraw()
        self.tray_left = 700
        for name, value in (("taskbar_geometry", lambda _view: self.geometry()),
                            ("fullscreen_app_active", lambda _view: None)):
            patcher = mock.patch.object(taskbar.TaskbarView, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        cfg = dict(DEFAULT_CONFIG, taskbar_side="right", taskbar_offset=0)
        self.view = taskbar.TaskbarView(types.SimpleNamespace(root=self.root, cfg=cfg))
        self.addCleanup(self.view.destroy)
        self.root.update()

    def geometry(self):
        return {"bar": (0, 400, 1000, 448), "edge": "bottom", "start": None,
                "tray": (self.tray_left, 400, 1000, 448), "visible": True, "secondary": False}

    def value_right(self):
        return self.taskbar.window_rect(self.view.own_hwnd())[2]

    def test_value_follows_the_tray(self):
        self.assertLessEqual(self.value_right(), 700)
        for self.tray_left in (668, 636, 700, 604):
            self.view.reposition()
            self.view.raise_now()   # come in _keep_on_taskbar, prima che Tk sia libero
            self.root.update()
            self.assertEqual(self.value_right(), self.tray_left - 4)


if __name__ == "__main__":
    unittest.main()