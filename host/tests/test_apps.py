"""Start-menu sync into a temp dir, slugs, window->app mapping, path translation, run targets."""

import base64
import configparser
import os
import tempfile
import unittest
from pathlib import Path

import testutil
from winlink import apps
from winlink.apps import AppIndex, AppStore, MenuPaths

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
APPS = [
    {"name": "Notepad", "aumid": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App",
     "icon": base64.b64encode(PNG).decode()},
    {"name": "Paint 100%", "aumid": r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\mspaint.exe", "icon": ""},
    {"name": "7-Zip File Manager", "aumid": r"{6D809377-6AF0-444B-8957-A3773F02200E}\7-Zip\7zFM.exe",
     "icon": base64.b64encode(PNG).decode()},
    {"name": "Uninstall 7-Zip", "aumid": r"{6D809377-6AF0-444B-8957-A3773F02200E}\7-Zip\Uninstall.exe",
     "icon": ""},
    {"name": "7-Zip Help", "aumid": r"{6D809377-6AF0-444B-8957-A3773F02200E}\7-Zip\7-zip.chm", "icon": ""},
    {"name": "Website", "aumid": "https://example.com/", "icon": ""},
]


class AppsSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.paths = MenuPaths.under(root / "data", root / "config")
        self.store = AppStore(root / "state")
        self.winlink = "/opt/win link/winlink"
        # a foreign desktop file that must never be touched
        self.paths.applications.mkdir(parents=True)
        self.foreign = self.paths.applications / "firefox.desktop"
        self.foreign.write_text("[Desktop Entry]\nName=Firefox\n")

    def tearDown(self):
        self.tmp.cleanup()

    def entries(self):
        return sorted(p.name for p in self.paths.applications.glob("winlink-*.desktop"))

    def test_slug_stable(self):
        a = apps.make_slug("Notepad", "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App")
        self.assertEqual(a, apps.make_slug("Notepad", "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"))
        self.assertRegex(a, r"^notepad-[0-9a-f]{6}$")
        self.assertNotEqual(a, apps.make_slug("Notepad", "Other!App"))
        self.assertEqual(apps.slug_base("Ünïcode ☃ !!"), "n-code")
        self.assertEqual(apps.slug_base("☃"), "app")

    def test_junk(self):
        self.assertTrue(apps.is_junk(APPS[3]))
        self.assertTrue(apps.is_junk(APPS[4]))
        self.assertTrue(apps.is_junk(APPS[5]))
        self.assertFalse(apps.is_junk(APPS[0]))

    def test_sync_writes_entries(self):
        rep = apps.sync(APPS, self.store, self.paths, self.winlink)
        self.assertEqual(len(rep.added), 3)
        self.assertEqual(len(self.entries()), 3 + 2)  # + fixed desktop/shutdown entries
        slug = self.store.apps[APPS[0]["aumid"]]["slug"]
        f = self.paths.applications / f"winlink-{slug}.desktop"
        cp = configparser.ConfigParser(interpolation=None)
        cp.optionxform = str
        cp.read(f)
        e = cp["Desktop Entry"]
        self.assertEqual(e["Name"], "Notepad")
        self.assertEqual(e["Exec"], f'"/opt/win link/winlink" run --app {slug} %F')
        self.assertEqual(e["Categories"], "X-WinLink;")
        self.assertTrue(e["Icon"].endswith(f"winlink-{slug}.png"))
        self.assertEqual(Path(e["Icon"]).read_bytes(), PNG)
        self.assertEqual(e["StartupNotify"], "false")
        # Paint has no icon -> generic icon; % in name is fine in Name=
        paint = self.store.apps[APPS[1]["aumid"]]
        self.assertIn("Name=Paint 100%", (self.paths.applications / f"winlink-{paint['slug']}.desktop").read_text())
        self.assertTrue((self.paths.menus / "winlink.menu").read_text().count("<Category>X-WinLink</Category>"))
        self.assertIn("Name=Windows Apps", (self.paths.directories / "winlink.directory").read_text())
        self.assertEqual(self.foreign.read_text(), "[Desktop Entry]\nName=Firefox\n")

    def test_resync_removes_vanished_and_keeps_slugs(self):
        apps.sync(APPS, self.store, self.paths, self.winlink)
        slug0 = self.store.apps[APPS[0]["aumid"]]["slug"]
        renamed = [dict(APPS[0], name="Notepad (new name)")] + APPS[2:3]
        rep = apps.sync(renamed, AppStore(self.store.path.parent), self.paths, self.winlink)
        store2 = AppStore(self.store.path.parent)
        self.assertEqual(store2.apps[APPS[0]["aumid"]]["slug"], slug0)  # slug kept despite rename
        self.assertEqual(rep.removed, ["Paint 100%"])
        self.assertEqual(rep.updated, ["Notepad (new name)"])
        self.assertEqual(len(self.entries()), 2 + 2)
        self.assertTrue(self.foreign.exists())

    def test_remove_hides_permanently(self):
        apps.sync(APPS, self.store, self.paths, self.winlink)
        app = apps.remove_app(self.store, self.paths, "Notepad")
        self.assertIsNotNone(app)
        self.assertFalse((self.paths.applications / f"winlink-{app['slug']}.desktop").exists())
        rep = apps.sync(APPS, self.store, self.paths, self.winlink)
        self.assertIn("Notepad", rep.hidden)
        self.assertNotIn(APPS[0]["aumid"], self.store.apps)
        self.assertTrue(self.store.unhide(APPS[0]["aumid"]))
        apps.sync(APPS, self.store, self.paths, self.winlink)
        self.assertIn(APPS[0]["aumid"], self.store.apps)

    def test_include_exclude_only(self):
        rep = apps.sync(APPS, self.store, self.paths, self.winlink, exclude="paint*;7-zip*")
        self.assertEqual(rep.added, ["Notepad"])
        rep = apps.sync(APPS, self.store, self.paths, self.winlink, only=["7-zip file*"], prune=False)
        self.assertEqual(rep.added, ["7-Zip File Manager"])
        self.assertEqual(len(self.store.apps), 2)  # Notepad kept by the --only run

    def test_clean_all(self):
        apps.sync(APPS, self.store, self.paths, self.winlink)
        n = apps.clean_all(self.store, self.paths)
        self.assertGreater(n, 5)
        self.assertEqual(self.entries(), [])
        self.assertTrue(self.foreign.exists())
        self.assertFalse((self.paths.menus / "winlink.menu").exists())

    def test_resolve(self):
        apps.sync(APPS, self.store, self.paths, self.winlink)
        slug = self.store.apps[APPS[2]["aumid"]]["slug"]
        self.assertEqual(self.store.resolve(slug)["name"], "7-Zip File Manager")
        self.assertEqual(self.store.resolve("7-zip file manager")["slug"], slug)
        self.assertEqual(self.store.resolve(APPS[0]["aumid"])["name"], "Notepad")
        self.assertEqual(self.store.resolve("note")["name"], "Notepad")
        self.assertIsNone(self.store.resolve("nonexistent"))

    def test_app_index(self):
        apps.sync(APPS, self.store, self.paths, self.winlink)
        idx = AppIndex(self.store, "user")
        s = {a["name"]: a["slug"] for a in self.store.apps.values()}
        self.assertEqual(idx.slug_for(aumid="microsoft.windowsnotepad_8wekyb3d8bbwe!App"), s["Notepad"])
        self.assertEqual(idx.slug_for(exe=r"C:\Program Files\7-Zip\7zFM.exe"), s["7-Zip File Manager"])
        self.assertEqual(idx.slug_for(exe=r"C:\Windows\system32\MSPAINT.EXE"), s["Paint 100%"])
        self.assertEqual(idx.slug_for(exe="mspaint.exe"), s["Paint 100%"])
        self.assertIsNone(idx.slug_for(exe=r"C:\x\unknown.exe"))
        self.store.learn_exe(r"C:\x\unknown.exe", s["Notepad"])
        idx = AppIndex(self.store, "user")
        self.assertEqual(idx.slug_for(exe=r"C:\X\Unknown.exe"), s["Notepad"])
        from types import SimpleNamespace
        self.assertEqual(idx.desktop_for(SimpleNamespace(aumid="", exe=r"C:\Program Files\7-Zip\7zFM.exe")),
                         "winlink-" + s["7-Zip File Manager"])


class PathTest(unittest.TestCase):
    def test_classify(self):
        c = apps.classify_target
        self.assertEqual(c(r"C:\Windows\notepad.exe"), "windows")
        self.assertEqual(c("c:/x"), "windows")
        self.assertEqual(c(r"\\server\share\x"), "windows")
        self.assertEqual(c("shell:AppsFolder\\X!App"), "windows")
        self.assertEqual(c("%windir%\\x"), "windows")
        self.assertEqual(c("https://example.com"), "windows")
        self.assertEqual(c("/home/u/doc.txt"), "linux")
        self.assertEqual(c("~/doc.txt"), "linux")
        self.assertEqual(c("notepad-123abc"), "app")

    def test_to_windows_path(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, "Docs dir"))
            f = os.path.join(home, "Docs dir", "a b.txt")
            Path(f).write_text("x")
            self.assertEqual(apps.to_windows_path(f, home), r"\\tsclient\home\Docs dir\a b.txt")
            self.assertEqual(apps.to_windows_path(home, home), r"\\tsclient\home")
            with self.assertRaises(ValueError):
                apps.to_windows_path("/etc/hosts", home)
            self.assertEqual(apps.to_windows_path("/etc/hosts", home, share_root=True),
                             r"\\tsclient\root\etc\hosts")

    def test_win_quote(self):
        q = apps.win_quote
        self.assertEqual(q("abc"), "abc")
        self.assertEqual(q("a b"), '"a b"')
        self.assertEqual(q(""), '""')
        self.assertEqual(q('a"b'), '"a\\"b"')
        self.assertEqual(q("C:\\dir with space\\"), '"C:\\dir with space\\\\"')
        self.assertEqual(q(r"\\tsclient\home\x y"), r'"\\tsclient\home\x y"')
        self.assertEqual(apps.win_cmdline(["a", "b c"]), 'a "b c"')

    def test_aumid_exe(self):
        self.assertEqual(apps.aumid_exe_path(r"{6D809377-6AF0-444B-8957-A3773F02200E}\7-Zip\7zFM.exe"),
                         r"C:\Program Files\7-Zip\7zFM.exe")
        self.assertEqual(apps.aumid_exe_path(r"{F1B32785-6FBA-4FCF-9D55-7B8E7F157091}\P\x.exe", "bob"),
                         r"C:\Users\bob\AppData\Local\P\x.exe")
        self.assertIsNone(apps.aumid_exe_path("Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"))
        self.assertIsNone(apps.aumid_exe_path(r"{00000000-0000-0000-0000-000000000000}\x.exe"))


class BuildLaunchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = str(root / "home")
        os.makedirs(self.home)
        self.doc = os.path.join(self.home, "my doc.txt")
        Path(self.doc).write_text("x")
        self.store = AppStore(root / "state")
        apps.sync(APPS, self.store, MenuPaths.under(root / "data"), "/x/winlink")
        self.cfg = testutil.fake_cfg()

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, *a, **kw):
        from winlink.cli import build_launch
        return build_launch(self.cfg, self.store, *a, home=self.home, **kw)

    def test_app_without_docs_uses_appsfolder(self):
        r = self.build("7-zip file manager", None, [])
        self.assertEqual(r["target"], "shell:AppsFolder\\" + APPS[2]["aumid"])
        self.assertEqual(r["args"], "")
        self.assertTrue(r["app"].startswith("7-zip-file-manager-"))

    def test_win32_app_with_doc(self):
        r = self.build("Paint 100%", self.doc, [])
        self.assertEqual(r["target"], r"C:\Windows\System32\mspaint.exe")
        self.assertEqual(r["args"], r'"\\tsclient\home\my doc.txt"')

    def test_packaged_app_with_doc(self):
        r = self.build(None, "Notepad", [self.doc])
        self.assertEqual(r["target"], "shell:AppsFolder\\" + APPS[0]["aumid"])
        self.assertEqual(r["args"], r'"\\tsclient\home\my doc.txt"')

    def test_linux_file_and_windows_path(self):
        r = self.build(None, self.doc, [])
        self.assertEqual(r["target"], r"\\tsclient\home\my doc.txt")
        self.assertIsNone(r["app"])
        r = self.build(None, r"C:\Windows\System32\cmd.exe", ["/k", "echo hi"])
        self.assertEqual(r["target"], r"C:\Windows\System32\cmd.exe")
        self.assertEqual(r["args"], '/k "echo hi"')  # "/k" is not an existing Linux path

    def test_unknown(self):
        with self.assertRaises(LookupError):
            self.build("nope", None, [])
        with self.assertRaises(LookupError):
            self.build(None, "nope-app", [])


if __name__ == "__main__":
    unittest.main()
