"""ctypes Xlib layer against the live X display (skipped without DISPLAY)."""

import os
import time
import unittest

import testutil  # noqa: F401
from winlink.linker import XSide, hwnd_from_wm_class, is_rail_window


@unittest.skipUnless(os.environ.get("DISPLAY"), "needs an X11 display")
class X11LiveTest(unittest.TestCase):
    def setUp(self):
        from winlink.x11 import X11
        self.x = X11()
        self.win = self.x.create_test_window("winlink unit test ü", "RAIL:0000BEEF", 40, 40, 300, 200)
        time.sleep(0.5)

    def tearDown(self):
        self.x.destroy_window(self.win)
        self.x.close()

    def test_enumerate_describe_and_link_key(self):
        found = self.x.windows_matching(lambda h: is_rail_window(*h))
        mine = [w for w in found if w.xid == self.win]
        self.assertEqual(len(mine), 1)
        w = mine[0]
        self.assertEqual(hwnd_from_wm_class(w.res_name, w.res_class), 0xBEEF)
        self.assertEqual(w.pid, os.getpid())
        self.assertEqual((w.w, w.h), (300, 200))
        self.assertTrue(w.mapped)
        self.assertEqual(w.wm_state, 1)  # WM managed it
        self.assertFalse(w.iconic)
        XSide.from_xwin(w)  # converts cleanly

    def test_desktop_file_and_withdraw(self):
        self.assertTrue(self.x.set_desktop_file(self.win, "winlink-test-123456"))
        self.assertEqual(self.x.describe(self.win).desktop_file, "winlink-test-123456")
        self.assertTrue(self.x.withdraw(self.win))
        time.sleep(0.3)
        d = self.x.describe(self.win)
        self.assertFalse(d.mapped)
        self.assertFalse(XSide.from_xwin(d).visible)

    def test_move_resize_override_redirect_window(self):
        win = self.x.create_test_window("winlink popup test", "RAIL:0000F00D", 0, 0, 1, 1,
                                        override_redirect=True)
        try:
            d = self.x.describe(win)
            self.assertTrue(d.override_redirect and d.mapped)
            self.assertEqual((d.x, d.y, d.w, d.h), (0, 0, 1, 1))
            self.assertEqual(d.wm_state, 0)          # no WM involved
            self.assertTrue(self.x.move_resize(win, 160, 73, 362, 457))
            d = self.x.describe(win)                 # applied synchronously
            self.assertEqual((d.x, d.y, d.w, d.h), (160, 73, 362, 457))
        finally:
            self.x.destroy_window(win)
        self.assertFalse(self.x.move_resize(0x7FFFFFF0, 1, 1, 10, 10))

    def test_vanished_window_is_none(self):
        self.assertIsNone(self.x.describe(0x7FFFFFF0))
        self.assertIsNone(self.x.class_hint(0x7FFFFFF0, cached=False))

    def test_screen_info(self):
        from winlink.x11 import display_scale_percent
        sw, sh = self.x.screen_size()
        self.assertGreater(sw, 0)
        self.assertGreaterEqual(display_scale_percent(self.x), 100)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(os.environ.get("DISPLAY"), "needs an X11 display")
class X11ButtonTest(unittest.TestCase):
    """What the notification menu needs: a grab on another client's window, press decoding."""

    def test_grab_on_foreign_window_and_press_decoding(self):
        import ctypes
        from winlink import x11
        owner, other = x11.X11(), x11.X11()
        self.addCleanup(owner.close)
        self.addCleanup(other.close)
        win = owner.lib.XCreateSimpleWindow(owner.dpy, owner.root, 0, 0, 10, 10, 0, 0, 0)  # never mapped
        owner.lib.XSync(owner.dpy, 0)
        self.addCleanup(owner.destroy_window, win)
        self.assertTrue(other.grab_button(win, 3))
        self.assertFalse(other.grab_button(0x7FFFFFF0, 3))      # no such window: an error, not a crash
        self.assertEqual(owner.button_presses(), [])
        ev = x11.XButtonEvent()
        ev.type, ev.window, ev.button, ev.x_root, ev.y_root = x11.ButtonPress, win, 3, 1234, 567
        other.lib.XSendEvent(other.dpy, win, 0, 0, ctypes.byref(ev))   # mask 0: to the window's creator
        other.lib.XSync(other.dpy, 0)
        owner.lib.XSync(owner.dpy, 0)
        self.assertGreaterEqual(owner.fileno(), 0)
        self.assertEqual(owner.button_presses(), [(win, 3, 1234, 567)])
