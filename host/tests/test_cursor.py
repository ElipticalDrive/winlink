import base64
import unittest
from unittest import mock

from winlink import cursor


class CursorSizeTest(unittest.TestCase):
    def test_base_size_matches_host(self):
        self.assertEqual(cursor.windows_base_size(24, 100), 32)   # defaults agree
        self.assertEqual(cursor.windows_base_size(30, 125), 32)   # KDE 125 %: 24 * 1.25
        self.assertEqual(cursor.windows_base_size(36, 100), 48)   # bigger host pointer
        self.assertEqual(cursor.windows_base_size(48, 200), 32)
        self.assertEqual(cursor.windows_base_size(72, 125), 80)   # snapped to 8
        self.assertEqual(cursor.windows_base_size(8, 100), 32)    # clamped
        self.assertEqual(cursor.windows_base_size(1000, 100), 256)

    def test_setting(self):
        with mock.patch.object(cursor, "host_cursor_px", return_value=30):
            self.assertEqual(cursor.target_base_size("auto", 125), 32)
        self.assertEqual(cursor.target_base_size(64, 125), 64)
        self.assertEqual(cursor.target_base_size("20", 125), 32)
        self.assertIsNone(cursor.target_base_size("off", 125))
        self.assertIsNone(cursor.target_base_size(False, 125))

    def test_host_px_fallbacks(self):
        x = mock.Mock()
        x.xresource.return_value = "30"
        self.assertEqual(cursor.host_cursor_px(125, x), 30)
        x.xresource.return_value = None
        with mock.patch.dict("os.environ", {"XCURSOR_SIZE": "48"}):
            self.assertEqual(cursor.host_cursor_px(125, x), 48)
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(cursor.host_cursor_px(150, x), 36)

    def test_command(self):
        cmd = cursor.apply_command(40)
        enc = cmd.rsplit(" ", 1)[1]
        script = base64.b64decode(enc).decode("utf-16-le")
        self.assertIn("-Value 40", script)
        self.assertIn("[IntPtr]40", script)
        self.assertLess(len(cmd), 8000)


if __name__ == "__main__":
    unittest.main()
