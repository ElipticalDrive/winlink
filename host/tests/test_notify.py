"""Toast notifications: sender names, the block list, the menu, the bridge (fake X11/agent)."""

import tempfile
import unittest
from pathlib import Path

import testutil  # noqa: F401  (sys.path)
from winlink import linker, notify

PS = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
BANNER = ["PopupHost", "Popup", "Move notification to Notification Center",
          "New notification from OneDrive, Turn On Windows Backup, Automatically save.. 1 of 1",
          "OneDrive", "Settings for this notification"]


def info(texts=(), hwnd=0x30144, senders=(), rect=(2065, 1355, 495, 190)):
    return {"ok": True, "hwnd": hwnd, "x": rect[0], "y": rect[1], "w": rect[2], "h": rect[3],
            "texts": list(texts), "elements": len(texts),
            "senders": [{"aumid": a, "name": n, "enabled": True, "last": t} for a, n, t in senders]}


class NamesTest(unittest.TestCase):
    def test_pretty_aumid(self):
        self.assertEqual(notify.pretty_aumid(PS), "powershell")
        self.assertEqual(notify.pretty_aumid("Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"), "WindowsNotepad")
        self.assertEqual(notify.pretty_aumid("Microsoft.SkyDrive.Desktop"), "Microsoft.SkyDrive.Desktop")

    def test_name_from_banner(self):
        self.assertEqual(notify.name_from_texts(BANNER), "OneDrive")
        self.assertEqual(notify.name_from_texts(["PopupHost", "Popup"]), "")

    def test_showing_ignores_the_empty_popup_host(self):
        self.assertTrue(notify.showing(info(BANNER)))
        self.assertFalse(notify.showing(info(["PopupHost", "Popup"])))
        self.assertFalse(notify.showing(info([])))
        self.assertFalse(notify.showing(info(BANNER, hwnd=0)))

    def test_sender_names_newest_first(self):
        s = notify.sender_names(info(BANNER, senders=[(PS, "", 100), ("Microsoft.SkyDrive.Desktop", "", 300),
                                                      ("Windows.SystemToast.StartupApp", "Startup App", 200)]),
                                {PS: {"name": "Windows PowerShell"}})
        self.assertEqual([(x["aumid"], x["name"]) for x in s],
                         [("Microsoft.SkyDrive.Desktop", "OneDrive"),          # from the banner
                          ("Windows.SystemToast.StartupApp", "Startup App"),   # from Windows
                          (PS, "Windows PowerShell")])                         # from the synced apps


class StoreMenuTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = notify.BlockStore(Path(self.tmp.name))

    def test_block_unblock_persist(self):
        self.store.block("Microsoft.SkyDrive.Desktop", "OneDrive")
        s2 = notify.BlockStore(Path(self.tmp.name))
        self.assertTrue(s2.is_blocked("microsoft.skydrive.desktop"))
        self.assertTrue(s2.unblock("Microsoft.SkyDrive.Desktop"))
        self.assertFalse(s2.unblock("Microsoft.SkyDrive.Desktop"))
        self.assertTrue(self.store.reload())
        self.assertEqual(self.store.blocked, {})

    def test_menu_offers_the_banner_sender_and_recent_ones(self):
        i = info(BANNER, senders=[("Microsoft.SkyDrive.Desktop", "", 1_000_000), (PS, "PS", 900_000),
                                  ("Old.App", "Old", 10_000)])
        items = notify.menu_items(i, self.store, now_ms=1_000_500)
        self.assertEqual([(lab, act) for lab, act, _a, _n in items],
                         [("Block notifications from OneDrive", "block"),
                          ("Block notifications from PS", "block"),
                          ("Dismiss (OneDrive)", "dismiss")])
        self.store.block("Microsoft.SkyDrive.Desktop")
        self.assertEqual(notify.menu_items(i, self.store, now_ms=1_000_500)[0][0], "Block notifications from PS")
        self.assertEqual(notify.menu_items(info(), self.store), [])

    def test_find_sender(self):
        s = notify.sender_names(info(senders=[(PS, "Windows PowerShell", 1), ("A.B", "Other", 2)]))
        self.assertEqual(notify.find_sender(s, "powershell")["aumid"], PS)
        self.assertIsNone(notify.find_sender(s, "o"))               # ambiguous
        self.store.block("Gone.App", "Gone")
        self.assertEqual(notify.find_sender(s, "gone", self.store)["aumid"], "Gone.App")

    def test_clear_command_is_one_encoded_powershell_call(self):
        import base64
        cmd = notify.clear_command("It's.App")
        ps = base64.b64decode(cmd.rsplit(" ", 1)[1]).decode("utf-16-le")
        self.assertIn("History.Clear('It''s.App')", ps)


class FakeXWin:
    def __init__(self, xid, hwnd, w=495, h=190, mapped=True):
        self.xid, self.res_class, self.w, self.h, self.mapped = xid, f"RAIL:{hwnd:08X}", w, h, mapped


class FakeX:
    def __init__(self):
        self.wins = []
        self.log = []

    def windows_matching(self, pred):
        return [w for w in self.wins if pred(("RAIL", w.res_class))]

    def map_raised(self, xid):
        self.log.append(("map", xid))
        next(w for w in self.wins if w.xid == xid).mapped = True

    def unmap(self, xid):
        self.log.append(("unmap", xid))
        next(w for w in self.wins if w.xid == xid).mapped = False

    def grab_button(self, xid, button=3):
        self.log.append(("grab", xid))
        return True

    def fileno(self):
        import os
        if not hasattr(self, "_pipe"):
            self._pipe = os.pipe()
        return self._pipe[0]

    def button_presses(self):
        return []

    def close(self):
        pass


class FakeAgent:
    def __init__(self):
        self.info = info()
        self.moves = []

    def toasts(self):
        return self.info

    def move(self, hwnd, x, y, w, h):
        self.moves.append((hwnd, x, y, w, h))
        self.info["h"] = h


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.agent, self.x, self.cleared, self.spawned = FakeAgent(), FakeX(), [], []
        self.store = notify.BlockStore(Path(self.tmp.name))
        self.bridge = notify.ToastBridge(self.agent, self.store, lambda: self.x, ["menu"],
                                         clear=lambda _ag, a: self.cleared.append(a),
                                         spawn=lambda argv, **kw: self.spawned.append(argv))
        self.addCleanup(self.bridge.close)
        self.xw = FakeXWin(0x99, 0x30144, mapped=True)
        self.x.wins = [self.xw]

    def test_window_is_shown_only_while_a_banner_is_up(self):
        self.bridge.step()                       # connected: FreeRDP mapped the empty window
        self.assertFalse(self.xw.mapped)
        self.assertEqual(self.bridge.hwnd, 0x30144)
        self.agent.info = info(BANNER, senders=[("Microsoft.SkyDrive.Desktop", "", 5)])
        self.bridge.step()
        self.assertTrue(self.xw.mapped)
        self.agent.info = info(["PopupHost", "Popup"])
        self.bridge.step()
        self.assertFalse(self.xw.mapped)

    def test_banner_of_a_blocked_sender_is_removed_not_shown(self):
        self.store.block("Microsoft.SkyDrive.Desktop", "OneDrive")
        self.xw.mapped = False
        self.agent.info = info(BANNER, senders=[("Microsoft.SkyDrive.Desktop", "", 5), (PS, "", 1)])
        self.bridge.step()
        for _ in range(100):
            if not self.bridge.clearing:
                break
            import time
            time.sleep(0.01)
        self.assertEqual(self.cleared, ["Microsoft.SkyDrive.Desktop"])
        self.assertFalse(self.xw.mapped)
        self.bridge.step()                       # same banner still reported: cleared once only
        self.assertEqual(len(self.cleared), 1)
        # an older banner of an allowed sender is what is left on screen: show it
        self.assertTrue(self.xw.mapped)

    def test_first_banner_of_a_new_window_gets_its_size(self):
        self.xw.w = self.xw.h = 1
        self.agent.info = info(BANNER, senders=[(PS, "", 5)])
        self.bridge.step()
        self.assertEqual(self.agent.moves, [(0x30144, 2065, 1355, 495, 191)])
        self.xw.w, self.xw.h = 495, 191          # FreeRDP followed
        self.bridge.step()
        self.assertEqual(self.agent.moves[-1], (0x30144, 2065, 1355, 495, 190))
        self.bridge.step()
        self.assertEqual(len(self.agent.moves), 2)

    def test_right_click_opens_the_menu_once(self):
        self.bridge.open_menu(100, 200)
        self.assertEqual(self.spawned, [["menu", "--at", "100,200"]])

    def test_toast_window_is_not_a_ghost_for_the_reconciler(self):
        r = linker.Reconciler()
        x = linker.XSide(xid=0x99, res_name="RAIL", res_class="RAIL:00030144", w=495, h=190)
        acts = [a.kind for t in range(6) for a in r.step(float(t), [], [x], extra_hwnds=(0x30144,)).actions]
        self.assertEqual(acts, [])
        acts = [a.kind for t in range(6, 12) for a in r.step(float(t), [], [x]).actions]
        self.assertEqual(acts, ["withdraw"])


if __name__ == "__main__":
    unittest.main()
