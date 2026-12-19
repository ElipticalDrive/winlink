"""Reconcile core: decisions as a pure function of the two window lists over time."""

import unittest

import testutil  # noqa: F401
from mockagent import window
from winlink.linker import (Calibration, Policy, Reconciler, WinWin, XSide, hwnd_from_wm_class,
                            presentable, win_rect, win_to_move_args, x_to_win_rect)


DIALOG = 0x94C80000  # popup, caption, sysmenu: no WS_THICKFRAME


def W(hwnd, **kw):
    kw.setdefault("style", 0x14CF0000)  # overlapped window with WS_THICKFRAME: resizable
    return WinWin.from_dict(window(hwnd, **kw))


def X(hwnd, xid=None, **kw):
    d = dict(xid=xid or (0x4000000 + hwnd), res_name="RAIL", res_class=f"RAIL:{hwnd:08X}",
             title="Untitled - Notepad", x=100, y=100, w=800, h=600)
    d.update(kw)
    return XSide(**d)


def kinds(res):
    return [a.kind for a in res.actions if a.kind != "set_desktop_file"]


class LinkKeyTest(unittest.TestCase):
    def test_rail_class(self):
        self.assertEqual(hwnd_from_wm_class("RAIL", "RAIL:0001A2B4"), 0x1A2B4)
        self.assertEqual(hwnd_from_wm_class("RAIL", "RAIL:FFFFFFFF"), 0xFFFFFFFF)
        self.assertIsNone(hwnd_from_wm_class("RAIL", "winlink"))
        self.assertIsNone(hwnd_from_wm_class("xterm", "XTerm"))

    def test_from_dict_masks_hwnd(self):
        self.assertEqual(WinWin.from_dict({"hwnd": -2}).hwnd, 0xFFFFFFFE)

    def test_presentable(self):
        self.assertTrue(presentable(W(1)))
        self.assertFalse(presentable(W(1, cloaked=True)))
        self.assertFalse(presentable(W(1, w=0)))
        self.assertFalse(presentable(W(1, **{"class": "Shell_TrayWnd"})))
        self.assertFalse(presentable(W(1, exstyle=0x80)))            # tool window
        self.assertTrue(presentable(W(1, exstyle=0x80 | 0x40000)))   # tool + appwindow
        self.assertFalse(presentable(W(1, exe=r"C:\ProgramData\winlink\winlink-agent.exe")))
        self.assertFalse(presentable(W(1, pid=77), agent_pid=77))

    def test_calibration(self):
        cal = Calibration(scale=1.25, dx=10, dy=-5)
        self.assertEqual(x_to_win_rect(X(1, x=100, y=200, w=80, h=40), cal), (135, 245, 100, 50))
        w = W(1, x=100, y=100, w=800, h=600)  # frame = 107,100 786x593
        fcal = Calibration(rect_mode="frame")
        self.assertEqual(win_to_move_args((107, 100, 786, 593), w, fcal), (100, 100, 800, 600))
        self.assertEqual(win_to_move_args((207, 150, 786, 593), w, fcal), (200, 150, 800, 600))
        d = W(2, x=880, y=533, w=160, h=133, style=0x94C801C5)  # no thick frame: the same rule
        self.assertEqual((d.fx, d.fy, d.fw, d.fh), (887, 533, 146, 126))
        self.assertEqual(win_rect(d, fcal), (887, 533, 146, 126))
        self.assertEqual(win_to_move_args((987, 500, 146, 126), d, fcal), (980, 500, 160, 133))


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        self.r = Reconciler(Calibration(rect_mode="window"), Policy(geometry_mode="apply"))

    def test_linked_ok(self):
        res = self.r.step(0, [W(1)], [X(1)], app_for=lambda w: "winlink-notepad-abc123")
        self.assertEqual(len(res.links), 1)
        self.assertEqual(res.links[0].xid, X(1).xid)
        self.assertEqual(res.links[0].issues, [])
        self.assertEqual([a.kind for a in res.actions], ["set_desktop_file"])
        self.assertEqual(res.actions[0].args, ("winlink-notepad-abc123",))
        # not repeated while the property is pending / once set
        res = self.r.step(1, [W(1)], [X(1)], app_for=lambda w: "winlink-notepad-abc123")
        self.assertEqual(res.actions, [])
        res = self.r.step(2, [W(1)], [X(1, desktop_file="winlink-notepad-abc123")],
                          app_for=lambda w: "winlink-notepad-abc123")
        self.assertEqual(res.actions, [])

    def test_missing_x_window_refresh_with_backoff(self):
        acts = []
        for t in range(0, 120):
            res = self.r.step(float(t), [W(1)], [])
            acts += [(t, a.kind) for a in res.actions]
        refreshes = [t for t, k in acts if k == "refresh"]
        self.assertEqual(refreshes, [3, 8, 23])  # after 3s, then +5, +15
        self.assertIn("log", [k for t, k in acts])  # gave up, logged once
        self.assertEqual(len([k for t, k in acts if k == "log"]), 1)

    def test_refresh_counter_resets_when_linked(self):
        for t in range(0, 5):
            self.r.step(float(t), [W(1)], [])
        self.r.step(5.0, [W(1)], [X(1)])
        res = [self.r.step(float(t), [W(1)], []) for t in range(6, 10)]
        self.assertEqual([a.kind for r in res for a in r.actions], ["refresh"])

    def test_minimized_window_without_presented_x_window_is_restored(self):
        # After a reconnect FreeRDP creates, but never maps, the X window of a minimized window.
        w, x = W(1, state="minimized"), X(1, mapped=False)
        acts = []
        for t in range(0, 30):
            acts += [(t, a.kind, a.args) for a in self.r.step(float(t), [w], [x]).actions]
        self.assertEqual([a for a in acts if a[1] == "show"], [(3, "show", ("restore",))])
        # an iconified X window is a presented one: nothing to do
        r = Reconciler(Calibration(rect_mode="window"), Policy())
        acts = [a.kind for t in range(0, 10)
                for a in r.step(float(t), [w], [X(1, mapped=False, iconic=True)]).actions]
        self.assertNotIn("show", acts)

    def test_reset_forgets_windows_of_the_old_client(self):
        for t in range(0, 60):
            self.r.step(float(t), [W(1)], [X(7)])          # gave up on 1, withdrew ghost 7
        self.assertTrue(self.r.withdrawn)
        self.r.reset()
        self.assertEqual((self.r.tracks, self.r.ghost_since, self.r.withdrawn), ({}, {}, set()))
        acts = [a.kind for t in range(60, 65) for a in self.r.step(float(t), [W(1)], []).actions]
        self.assertEqual(acts, ["refresh"])                 # counted from the start again

    def test_ghost_withdraw(self):
        res = self.r.step(0, [], [X(7)])
        self.assertEqual(kinds(res), [])
        self.assertEqual(res.ghosts, [X(7).xid])
        res = self.r.step(1, [], [X(7)])
        self.assertEqual(kinds(res), [])
        res = self.r.step(2.5, [], [X(7)])
        self.assertEqual(kinds(res), ["withdraw"])
        self.assertEqual(res.actions[0].xid, X(7).xid)
        # not repeated while the X window lingers
        self.assertEqual(kinds(self.r.step(3.5, [], [X(7)])), [])
        # hidden X windows are not ghosts
        self.assertEqual(self.r.step(10, [], [X(8, mapped=False)]).ghosts, [])

    def test_ghost_requires_unfiltered_absence(self):
        # HWND still exists on Windows (just not presentable): not a ghost
        res = self.r.step(10, [W(7, cloaked=True)], [X(7)])
        res = self.r.step(13, [W(7, cloaked=True)], [X(7)])
        self.assertEqual(kinds(res), [])

    def test_state_mismatch_applies_linux_state(self):
        self.assertEqual(kinds(self.r.step(0, [W(1)], [X(1, iconic=True)])), [])
        self.assertEqual(kinds(self.r.step(1, [W(1)], [X(1, iconic=True)])), [])
        res = self.r.step(1.6, [W(1)], [X(1, iconic=True)])
        self.assertEqual(kinds(res), ["show"])
        self.assertEqual(res.actions[0].args, ("minimize",))
        # rate limited
        self.assertEqual(kinds(self.r.step(2.0, [W(1)], [X(1, iconic=True)])), [])
        res = self.r.step(7.0, [W(1, state="normal")], [X(1, maximized=True)])
        res = self.r.step(8.6, [W(1, state="normal")], [X(1, maximized=True)])
        self.assertEqual([a.args for a in res.actions if a.kind == "show"], [("maximize",)])

    def test_state_flapping_not_corrected(self):
        for t, ic in [(0, True), (1, False), (2, True), (3, False)]:
            res = self.r.step(float(t), [W(1)], [X(1, iconic=ic)])
            self.assertEqual(kinds(res), [])

    def test_state_correction_backs_off(self):
        shows = []
        for i in range(200):
            t = i * 0.5
            res = self.r.step(t, [W(1)], [X(1, iconic=True)])
            shows += [(t, a.kind) for a in res.actions if a.kind in ("show", "x_state")]
        # 3 tries 5s apart, alternating direction (Windows <- X, then X <- Windows), then back-off
        self.assertEqual(shows[:3], [(1.5, "show"), (6.5, "x_state"), (11.5, "show")])
        shows = [t for t, _ in shows]
        self.assertGreaterEqual(shows[3] - shows[2], 60)

    def test_geometry_new_window_x_adopts_windows(self):
        w = [W(1, x=100, y=100)]
        xs = [X(1, x=300, y=150)]
        self.assertEqual(kinds(self.r.step(0, w, xs)), [])
        self.assertEqual(kinds(self.r.step(1, w, xs)), [])   # stable from now
        self.assertEqual(kinds(self.r.step(2, w, xs)), [])
        res = self.r.step(2.6, w, xs)
        self.assertEqual(kinds(res), ["x_move"])
        self.assertEqual(res.actions[0].args, (100, 100, 800, 600))

    def test_geometry_user_moved_x_windows_follows(self):
        w = [W(1, x=100, y=100)]
        self.r.step(0, w, [X(1, x=100, y=100)])
        self.r.step(1, w, [X(1, x=300, y=150)])  # user moved the X window
        self.assertEqual(kinds(self.r.step(2, w, [X(1, x=300, y=150)])), [])
        res = self.r.step(3.6, w, [X(1, x=300, y=150)])
        self.assertEqual(kinds(res), ["move"])
        self.assertEqual(res.actions[0].args, (300, 150, 800, 600))
        # Windows refuses (e.g. minimum size): next attempt adopts the Windows rect on X
        res = self.r.step(9.0, w, [X(1, x=300, y=150)])
        self.assertEqual(kinds(res), ["x_move"])

    def test_state_windows_side_change_pushed_to_x(self):
        self.r.step(0, [W(1, state="minimized")], [X(1, iconic=True)])
        self.r.step(1, [W(1, state="normal")], [X(1, iconic=True)])  # restored on Windows
        self.r.step(2, [W(1, state="normal")], [X(1, iconic=True)])
        res = self.r.step(3, [W(1, state="normal")], [X(1, iconic=True)])
        self.assertEqual([(a.kind, a.args) for a in res.actions], [("x_state", ("normal", "minimized"))])

    def test_x_taskbar_fix_only_for_app_windows(self):
        res = self.r.step(0, [W(1)], [X(1, skip_taskbar=True, window_type="_NET_WM_WINDOW_TYPE_DIALOG")])
        self.assertEqual(kinds(res), ["x_taskbar"])
        self.assertEqual(kinds(self.r.step(1, [W(1)], [X(1, skip_taskbar=True)])), [])  # once per xid
        uac = W(2, style=0x96C80000, exstyle=0x200108)  # no minimize box: a dialog
        self.assertEqual(kinds(self.r.step(2, [uac], [X(2, window_type="_NET_WM_WINDOW_TYPE_DIALOG")])), [])

    def test_untitled_uwp_frame_not_presentable(self):
        self.assertFalse(presentable(W(1, title="", **{"class": "ApplicationFrameWindow"})))
        self.assertTrue(presentable(W(1, title="Calculator", **{"class": "ApplicationFrameWindow"})))

    def test_geometry_not_while_dragging(self):
        w = [W(1, x=100, y=100)]
        for t in range(10):
            res = self.r.step(float(t), w, [X(1, x=200 + 20 * t, y=150)])
            self.assertEqual(kinds(res), [], t)

    def test_geometry_tolerance_and_minimized(self):
        self.assertEqual(kinds(self.r.step(0, [W(1)], [X(1, x=103)])), [])
        for t in (1, 2, 3, 4):
            self.assertEqual(kinds(self.r.step(t, [W(1)], [X(1, x=103)])), [])
        r = Reconciler(Calibration(rect_mode="window"), Policy(geometry_mode="apply", state_mode="off"))
        for t in (0, 1, 2, 3, 4):
            res = r.step(t, [W(1, state="minimized", x=-32000, y=-32000)], [X(1, iconic=True)])
            self.assertEqual(kinds(res), [])

    def test_geometry_log_only_default(self):
        r = Reconciler(Calibration(rect_mode="window"), Policy(geometry_mode="log"))
        acts = []
        for t in range(6):
            acts += r.step(float(t), [W(1)], [X(1, x=400)]).actions
        self.assertEqual([a.kind for a in acts], ["log"])  # logged once, no move
        self.assertIn("geometry", acts[0].reason)

    def test_override_redirect_ignored_for_state_geometry(self):
        for t in range(6):
            res = self.r.step(float(t), [W(1)], [X(1, x=500, override_redirect=True, iconic=False,
                                                    maximized=True)])
            self.assertEqual(kinds(res), [])

    def test_unplaced_popup_is_placed_at_once(self):
        menu = W(2, title="PopupHost", style=0x94000000, exstyle=0x8200000, owner=1,
                 x=160, y=73, w=362, h=457, **{"class": "Microsoft.UI.Content.PopupWindowSiteBridge"})
        self.assertFalse(presentable(menu))
        stuck = X(2, x=0, y=0, w=1, h=1, override_redirect=True)
        res = self.r.step(0, [W(1), menu], [X(1), stuck])
        self.assertEqual([(a.kind, a.xid, a.args) for a in res.actions],
                         [("x_place", stuck.xid, (160, 73, 362, 457))])
        placed = X(2, x=160, y=73, w=362, h=457, override_redirect=True)
        self.assertEqual(kinds(self.r.step(1, [W(1), menu], [X(1), placed])), [])
        # not: placed popups, unmapped ones, managed windows, windows without a real rect
        for w, x in ((menu, X(2, w=1, h=1, override_redirect=True, mapped=False)),
                     (menu, X(2, w=1, h=1)),
                     (W(2, owner=1, title="", w=0, h=0), stuck),
                     (W(2, owner=1, title="", cloaked=True), stuck)):
            r = Reconciler(Calibration(rect_mode="window"), Policy(geometry_mode="apply", state_mode="off"))
            self.assertEqual([a.kind for a in r.step(0, [W(1), w], [X(1), x]).actions
                              if a.kind == "x_place"], [])

    def test_unplaced_popup_scale_and_modes(self):
        menu = W(2, title="", owner=1, exstyle=0x8000000, x=210, y=95, w=250, h=500)
        stuck = X(2, w=1, h=1, override_redirect=True)
        r = Reconciler(Calibration(rect_mode="window", scale=1.25, dx=10, dy=-5),
                       Policy(geometry_mode="apply"))
        self.assertEqual(r.step(0, [menu], [stuck]).actions[0].args, (160, 80, 200, 400))
        r = Reconciler(policy=Policy(geometry_mode="log"))
        acts = [a for t in range(4) for a in r.step(float(t), [menu], [stuck]).actions]
        self.assertEqual([a.kind for a in acts], ["log"])
        r = Reconciler(policy=Policy(geometry_mode="off"))
        self.assertEqual(r.step(0, [menu], [stuck]).actions, [])

    def test_unplaced_popup_gives_up_when_reverted(self):
        menu = W(2, title="", owner=1, exstyle=0x8000000)
        stuck = X(2, w=1, h=1, override_redirect=True)
        placed = X(2, override_redirect=True)
        seq = [stuck, stuck, placed, stuck, stuck, stuck, stuck]   # the RDP client keeps reverting
        acts = [a.kind for t, x in enumerate(seq) for a in self.r.step(float(t), [menu], [x]).actions]
        self.assertEqual(acts, ["x_place"] * 3 + ["log"])
        self.r.step(10, [menu], [X(2, w=1, h=1, override_redirect=True, mapped=False)])  # closed
        self.assertEqual(kinds(self.r.step(11, [menu], [stuck])), ["x_place"])           # shown again

    def test_placed_popup_shown_again_elsewhere_is_moved(self):
        menu = W(2, title="", owner=1, exstyle=0x8000000, x=160, y=73, w=362, h=457)
        old = X(2, x=160, y=73, w=362, h=457, override_redirect=True)
        # a popup the client placed itself is never touched, wherever it is
        places = lambda res: [a.args for a in res.actions if a.kind == "x_place"]
        other = W(2, title="", owner=1, exstyle=0x8000000, x=400, y=300, w=362, h=457)
        self.assertEqual(places(self.r.step(0, [other], [old])), [])
        self.assertEqual(len(places(self.r.step(1, [menu], [X(2, w=1, h=1, override_redirect=True)]))), 1)
        self.assertEqual(places(self.r.step(2, [menu], [old])), [])
        self.r.step(3, [menu], [X(2, x=160, y=73, w=362, h=457, override_redirect=True, mapped=False)])
        self.assertEqual(places(self.r.step(4, [other], [old])), [(400, 300, 362, 457)])

    def test_new_window_at_origin_is_moved_at_once(self):
        dlg = [W(1, x=995, y=566, w=570, h=469)]
        res = self.r.step(0, dlg, [X(1, x=0, y=0, w=2560, h=1545)])
        self.assertEqual([(a.kind, a.args) for a in res.actions], [("x_move", (995, 566, 570, 469))])
        for t in (1, 2, 3, 4):   # once per X window; the settled rule takes over (rate-limited)
            self.assertEqual(kinds(self.r.step(t, dlg, [X(1, x=0, y=0, w=2560, h=1545)])), [])
        # a window that really is at the origin, or merely off by a frame border: no snap
        for w, x in ((W(1, x=0, y=0), X(1, x=0, y=0, w=1600, h=600)), (W(1, x=8, y=0), X(1, x=0, y=0))):
            r = Reconciler(Calibration(rect_mode="window"), Policy(geometry_mode="apply"))
            self.assertEqual(kinds(r.step(0, [w], [x])), [])

    def test_origin_snap_only_for_new_windows_and_apply_mode(self):
        w = [W(1, x=400, y=300)]
        self.r.step(0, w, [X(1, x=400, y=300)])
        for t in (6, 7):         # long linked: the user put it there, Windows follows
            self.assertEqual(kinds(self.r.step(t, w, [X(1, x=0, y=0)])), [])
        self.assertEqual(kinds(self.r.step(8.6, w, [X(1, x=0, y=0)])), ["move"])
        r = Reconciler(Calibration(rect_mode="window"), Policy(geometry_mode="log"))
        self.assertEqual(kinds(r.step(0, w, [X(1, x=0, y=0)])), [])

    def test_fixed_size_window_x_shows_window_rect_or_frame(self):
        # live: window rect 136x133, DWM frame 122x126 (inset 7/0/7/7)
        dlg = W(1, style=DIALOG, x=1464, y=462, w=136, h=133)
        self.assertEqual(win_rect(dlg, Calibration()), (1471, 462, 122, 126))
        for xs in (X(1, x=1464, y=462, w=136, h=133),      # X == full window rect
                   X(1, x=1471, y=462, w=122, h=126),      # X == frame rect
                   X(1, x=1471, y=462, w=170, h=150)):     # any size: never a mismatch
            for rect_mode in ("frame", "window"):
                r = Reconciler(Calibration(rect_mode=rect_mode), Policy(geometry_mode="apply"))
                for t in range(30):
                    self.assertEqual(kinds(r.step(float(t), [dlg], [xs])), [], (xs, rect_mode))
        # a resizable window with the same numbers is corrected as before
        r = Reconciler(Calibration(), Policy(geometry_mode="apply"))
        win, xs = W(1, x=1464, y=462, w=136, h=133), X(1, x=1464, y=462, w=136, h=133)
        acts = [a for t in range(4) for a in r.step(float(t), [win], [xs]).actions]
        self.assertEqual([(a.kind, a.args) for a in acts], [("x_move", (1471, 462, 122, 126))])

    def test_fixed_size_window_position_only(self):
        dlg = W(1, style=DIALOG, x=1464, y=462, w=136, h=133)
        # moved on X (X == window rect): Windows follows by the offset, its size unchanged
        r = Reconciler(Calibration(), Policy(geometry_mode="apply"))
        r.step(0, [dlg], [X(1, x=1464, y=462, w=136, h=133)])
        acts = [a for t in range(1, 5) for a in r.step(float(t), [dlg], [X(1, x=1500, y=500, w=136, h=133)]).actions]
        self.assertEqual([(a.kind, a.args) for a in acts], [("move", (1500, 500, 136, 133))])
        # the same with X == frame rect: the offset is taken from the frame origin
        r = Reconciler(Calibration(), Policy(geometry_mode="apply"))
        r.step(0, [dlg], [X(1, x=1471, y=462, w=122, h=126)])
        acts = [a for t in range(1, 5) for a in r.step(float(t), [dlg], [X(1, x=1507, y=500, w=122, h=126)]).actions]
        self.assertEqual([(a.kind, a.args) for a in acts], [("move", (1500, 500, 136, 133))])
        # a new window misplaced on X: X moves, keeping its own size
        for xw, xh, want in ((136, 133, (1464, 462, 136, 133)), (122, 126, (1471, 462, 122, 126))):
            r = Reconciler(Calibration(), Policy(geometry_mode="apply"))
            acts = [a for t in range(4) for a in r.step(float(t), [dlg], [X(1, x=300, y=150, w=xw, h=xh)]).actions]
            self.assertEqual([(a.kind, a.args) for a in acts], [("x_move", want)])
        # the origin snap keeps the X size too
        r = Reconciler(Calibration(rect_mode="window"), Policy(geometry_mode="apply"))
        res = r.step(0, [W(1, style=DIALOG, x=995, y=566, w=570, h=469)], [X(1, x=0, y=0, w=584, h=476)])
        self.assertEqual([(a.kind, a.args) for a in res.actions], [("x_move", (995, 566, 584, 476))])

    def test_title_mismatch_logged_once(self):
        acts = []
        for t in range(3):
            acts += self.r.step(float(t), [W(1, title="A")], [X(1, title="B")]).actions
        self.assertEqual([a.kind for a in acts], ["log"])

    def test_fallback_link_by_title_and_geometry(self):
        x = XSide(xid=0x99, res_name="RAIL", res_class="custom", title="Untitled - Notepad",
                  x=101, y=99, w=800, h=600)
        res = self.r.step(0, [W(1)], [x])
        self.assertEqual(res.links[0].xid, 0x99)
        self.assertEqual(res.unlinked_x, [])

    def test_counts_and_unlinked(self):
        other = XSide(xid=0x77, res_name="RAIL", res_class="custom", title="zzz", x=5, y=5, w=5, h=5)
        res = self.r.step(0, [W(1), W(2, cloaked=True)], [X(1), X(2), X(3), other])
        self.assertEqual(res.presentable, 1)
        self.assertEqual(sorted(res.unlinked_x), sorted([X(2).xid, 0x77]))  # X(3) is a ghost
        self.assertEqual(res.ghosts, [X(3).xid])

    def test_tracks_pruned(self):
        self.r.step(0, [W(1)], [X(1)])
        self.r.step(1, [], [])
        self.assertEqual(self.r.tracks, {})


if __name__ == "__main__":
    unittest.main()
