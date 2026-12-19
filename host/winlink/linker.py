"""Pure window-link / reconcile core (no I/O): pairs Windows HWNDs with X11 windows.

Inputs per poll: the agent's `list` (Windows side) and X11 snapshots of the
FreeRDP RemoteApp windows (Linux side).  Output: the link table plus a list of
`Action`s (refresh / withdraw / show / move / set_desktop_file / log) that the
daemon executes.  Linux is the authority for user intent; Windows is adjusted.

Calibration points (each one small function / dataclass, adjust after live tests):
  * `hwnd_from_wm_class`  - link key: FreeRDP sets WM_CLASS res_class to
                            "RAIL:%08X" of the RAIL windowId (= HWND on a Windows server).
  * `win_rect`            - which Windows rect corresponds to the X window
                            (FreeRDP positions X windows at windowOffset/windowWidth,
                            i.e. GetWindowRect, not the DWM frame bounds).
  * `x_to_win_rect`       - X root coordinates -> Windows virtual-desktop coordinates.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

WS_CHILD = 0x40000000
WS_POPUP = 0x80000000
WS_CAPTION = 0x00C00000
WS_MINIMIZEBOX = 0x00020000
WS_THICKFRAME = 0x00040000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_NOACTIVATE = 0x08000000

# Shell / infrastructure windows that RAIL never presents as app windows.
SHELL_CLASSES = {
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "NotifyIconOverflowWindow",
    "TaskListThumbnailWnd", "IME", "MSCTFIME UI", "Default IME", "tooltips_class32",
    "CicMarshalWnd", "XamlExplorerHostIslandWindow", "TopLevelWindowForOverflowXamlIsland",
    "Windows.Internal.Shell.TabProxyWindow", "PseudoConsoleWindow", "RAIL_WINDOW",
    "TscShellContainerClass", "EdgeUiInputTopWndClass", "ForegroundStaging", "ApplicationManager_DesktopShellWindow",
}
SHELL_EXES = {
    "rdpinit.exe", "rdpshell.exe", "rdpclip.exe", "shellexperiencehost.exe",
    "startmenuexperiencehost.exe", "searchhost.exe", "searchapp.exe", "textinputhost.exe",
    "lockapp.exe", "ctfmon.exe", "winlink-agent.exe", "widgets.exe", "shellhost.exe",
}
_RAIL_CLASS_RE = re.compile(r"^RAIL:([0-9A-Fa-f]{1,16})$")


# ----------------------------------------------------------------------------
# data
# ----------------------------------------------------------------------------
@dataclass
class WinWin:
    """One Windows top-level window as reported by the agent's `list`."""
    hwnd: int
    pid: int = 0
    exe: str = ""
    title: str = ""
    cls: str = ""
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    fx: int = 0
    fy: int = 0
    fw: int = 0
    fh: int = 0
    state: str = "normal"
    style: int = 0
    exstyle: int = 0
    owner: int = 0
    cloaked: bool = False
    aumid: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> "WinWin":
        def i(k):
            try:
                return int(d.get(k) or 0)
            except (TypeError, ValueError):
                return 0
        return cls(hwnd=i("hwnd") & 0xFFFFFFFF, pid=i("pid"), exe=str(d.get("exe") or ""),
                   title=str(d.get("title") or ""), cls=str(d.get("class") or ""),
                   x=i("x"), y=i("y"), w=i("w"), h=i("h"),
                   fx=i("fx"), fy=i("fy"), fw=i("fw"), fh=i("fh"),
                   state=str(d.get("state") or "normal"), style=i("style") & 0xFFFFFFFF,
                   exstyle=i("exstyle") & 0xFFFFFFFF, owner=i("owner") & 0xFFFFFFFF,
                   cloaked=bool(d.get("cloaked")), aumid=str(d.get("aumid") or ""))

    @property
    def exe_base(self) -> str:
        return self.exe.replace("/", "\\").rsplit("\\", 1)[-1].lower()


@dataclass
class XSide:
    """The subset of an X11 window snapshot the reconciler needs (see x11.XWin)."""
    xid: int
    res_name: str = ""
    res_class: str = ""
    title: str = ""
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    mapped: bool = True
    iconic: bool = False
    maximized: bool = False
    override_redirect: bool = False
    desktop_file: str = ""
    skip_taskbar: bool = False
    window_type: str = ""

    @classmethod
    def from_xwin(cls, xw) -> "XSide":
        return cls(xid=xw.xid, res_name=xw.res_name, res_class=xw.res_class, title=xw.title,
                   x=xw.x, y=xw.y, w=xw.w, h=xw.h, mapped=xw.mapped, iconic=xw.iconic,
                   maximized=xw.maximized, override_redirect=xw.override_redirect,
                   desktop_file=xw.desktop_file,
                   skip_taskbar="_NET_WM_STATE_SKIP_TASKBAR" in xw.net_state,
                   window_type=getattr(xw, "window_type", ""))

    @property
    def visible(self) -> bool:
        return self.mapped or self.iconic

    @property
    def state(self) -> str:
        return "minimized" if self.iconic else "maximized" if self.maximized else "normal"


@dataclass
class Calibration:
    rect_mode: str = "frame"    # "frame" (DWM fx/fy/fw/fh, verified live) or "window" (GetWindowRect)
    scale: float = 1.0          # Windows px per X px
    dx: int = 0                 # Windows origin offset relative to X root
    dy: int = 0
    tolerance: int = 4          # px


@dataclass
class Policy:
    settle: float = 1.5            # a mismatch must persist this long before acting
    refresh_after: float = 3.0     # presentable window without X window -> refresh
    refresh_backoff: tuple = (5.0, 15.0, 45.0)
    max_refresh: int = 3
    ghost_after: float = 2.0       # X window whose HWND is gone -> withdraw
    correction_interval: float = 5.0
    max_corrections: int = 3       # per kind before backing off
    giveup_backoff: float = 60.0
    state_mode: str = "apply"      # apply | log | off
    geometry_mode: str = "log"     # apply | log | off  (log until calibrated)
    snap_window: float = 5.0       # a new X window parked at the root origin is moved at once
    snap_min: int = 32             # ... if it is at least this far (px) from the Windows rect
    desktop_file_mode: str = "apply"


@dataclass
class Action:
    kind: str                 # refresh | withdraw | show | move | relayout | x_state | x_move | x_place | set_desktop_file | log
    hwnd: int = 0
    xid: int = 0
    args: tuple = ()
    reason: str = ""

    def __str__(self):
        tgt = f"hwnd={self.hwnd:#x}" if self.hwnd else ""
        if self.xid:
            tgt += f" xid={self.xid:#x}"
        return f"{self.kind} {tgt} {self.args if self.args else ''} ({self.reason})".replace("  ", " ")


@dataclass
class Link:
    hwnd: int
    xid: int | None
    title: str
    exe: str
    app: str | None
    win_state: str
    x_state: str | None
    win_rect: tuple
    x_rect: tuple | None          # raw X root rect
    x_rect_win: tuple | None      # X rect mapped into Windows coordinates
    frame_rect: tuple
    issues: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class StepResult:
    links: list
    actions: list
    presentable: int
    ghosts: list
    unlinked_x: list


# ----------------------------------------------------------------------------
# calibration points
# ----------------------------------------------------------------------------
def hwnd_from_wm_class(res_name: str, res_class: str) -> int | None:
    """Link key: FreeRDP xf_AppWindowCreate sets res_class = "RAIL:%08X" (windowId)."""
    m = _RAIL_CLASS_RE.match(res_class or "")
    return int(m.group(1), 16) & 0xFFFFFFFF if m else None


def is_rail_window(res_name: str, res_class: str) -> bool:
    return res_name == "RAIL" or (res_class or "").startswith("RAIL:")


def win_rect(w: WinWin, cal: Calibration) -> tuple:
    """The Windows rect that the X window is expected to cover."""
    if cal.rect_mode == "frame" and w.fw > 0 and w.fh > 0:
        return (w.fx, w.fy, w.fw, w.fh)
    return (w.x, w.y, w.w, w.h)


def x_to_win_rect(x: XSide, cal: Calibration) -> tuple:
    """X root-coordinate rect -> Windows virtual-desktop rect."""
    s = cal.scale
    return (round(x.x * s) + cal.dx, round(x.y * s) + cal.dy, round(x.w * s), round(x.h * s))


def win_to_x_rect(r: tuple, cal: Calibration) -> tuple:
    """Inverse of x_to_win_rect: Windows rect -> X root rect."""
    s = cal.scale or 1.0
    return (round((r[0] - cal.dx) / s), round((r[1] - cal.dy) / s), round(r[2] / s), round(r[3] / s))


def win_to_move_args(target: tuple, w: WinWin, cal: Calibration) -> tuple:
    """Convert a desired rect (in win_rect space) into `move` args (GetWindowRect space)."""
    if cal.rect_mode == "frame" and w.fw > 0 and w.fh > 0:
        l, t = w.fx - w.x, w.fy - w.y
        r, b = (w.x + w.w) - (w.fx + w.fw), (w.y + w.h) - (w.fy + w.fh)
        x, y, ww, hh = target
        return (x - l, y - t, ww + l + r, hh + t + b)
    return tuple(target)


def fixed_rects(w: WinWin) -> list:
    """Rects as which the RDP client may show a fixed-size window (no WS_THICKFRAME): its
    DWM frame or its full GetWindowRect, whatever rect_mode says for resizable windows."""
    rects = [(w.x, w.y, w.w, w.h)]
    if w.fw > 0 and w.fh > 0:
        rects.insert(0, (w.fx, w.fy, w.fw, w.fh))
    return rects


def fixed_ref_rect(w: WinWin, xr_w: tuple, cal: Calibration) -> tuple:
    """Of those rects, the one the X window (in Windows coordinates) shows: by its size,
    win_rect() if that does not tell."""
    return min(fixed_rects(w), key=lambda r: (abs(r[2] - xr_w[2]) + abs(r[3] - xr_w[3]),
                                              r != win_rect(w, cal)))


# ----------------------------------------------------------------------------
# filters
# ----------------------------------------------------------------------------
def presentable(w: WinWin, agent_pid: int = 0) -> bool:
    """Would RAIL present this window as a user-visible app window?"""
    if w.cloaked or w.w <= 0 or w.h <= 0:
        return False
    if w.style & WS_CHILD:
        return False
    if agent_pid and w.pid == agent_pid:
        return False
    if w.cls in SHELL_CLASSES or w.exe_base in SHELL_EXES:
        return False
    if (w.exstyle & WS_EX_TOOLWINDOW) and not (w.exstyle & WS_EX_APPWINDOW):
        return False
    if (w.exstyle & WS_EX_NOACTIVATE) and not (w.exstyle & WS_EX_APPWINDOW):
        return False
    if not w.title and not (w.style & WS_CAPTION) and w.owner:
        return False  # untitled owned popups (menus, dropdowns) are transient
    if not w.title and w.cls == "ApplicationFrameWindow":
        return False  # empty UWP frame host (splash / suspended app), never presented by RAIL
    return True


def wants_taskbar(w: WinWin) -> bool:
    """A top-level app window (unowned, captioned or APPWINDOW) belongs in the task manager.

    FreeRDP marks some of these (e.g. UWP ApplicationFrameWindow, created as WS_POPUP)
    as dialog + skip-taskbar; the reconciler undoes that.
    """
    if w.owner and not (w.exstyle & WS_EX_APPWINDOW):
        return False
    if w.exstyle & WS_EX_APPWINDOW:
        return True
    # dialogs (e.g. the UAC prompt) have no minimize box: leave FreeRDP's dialog typing alone
    return (w.style & WS_CAPTION) == WS_CAPTION and bool(w.style & WS_MINIMIZEBOX)


def _close(a: tuple, b: tuple, tol: int) -> bool:
    return all(abs(p - q) <= tol for p, q in zip(a, b))


# ----------------------------------------------------------------------------
# reconciler
# ----------------------------------------------------------------------------
@dataclass
class _Track:
    first_seen: float
    unlinked_since: float | None = None
    refresh_count: int = 0
    next_refresh: float = 0.0
    refresh_gave_up: bool = False
    state_since: float | None = None
    state_target: str | None = None
    geom_since: float | None = None
    geom_logged: tuple | None = None
    last_x_rect: tuple | None = None
    last_w_rect: tuple | None = None
    corrections: dict = field(default_factory=dict)      # kind -> count
    next_correction: dict = field(default_factory=dict)  # kind -> time
    desktop_set: tuple | None = None                      # (xid, app, time)
    title_logged: tuple | None = None
    prev_x_state: str | None = None
    prev_w_state: str | None = None
    state_auth: str = "x"
    geom_auth: str = "w"         # new windows: the app placed itself; X placement is WM noise
    taskbar_fixed: int = 0
    x_acted_until: float = 0.0   # X changes before this time were caused by us
    unhidden: bool = False       # restored once because its X window was never presented
    linked: tuple | None = None  # (xid, time it was first seen linked)
    snapped: int = 0             # xid that got its one immediate placement


class Reconciler:
    def __init__(self, cal: Calibration | None = None, policy: Policy | None = None):
        self.cal = cal or Calibration()
        self.policy = policy or Policy()
        self.tracks: dict[int, _Track] = {}
        self.ghost_since: dict[int, float] = {}
        self.withdrawn: set[int] = set()
        self.popups: dict[int, list] = {}   # xid -> [placements, logged, rect] of unplaced popups
        self.placed: set[int] = set()       # popup xids we placed: the client never will

    def reset(self):
        """Forget all windows: the RDP client was restarted, its X windows are new ones
        (with the window ids of the old ones)."""
        self.tracks.clear()
        self.ghost_since.clear()
        self.withdrawn.clear()
        self.popups.clear()
        self.placed.clear()

    # rate limiting of corrective actions --------------------------------------
    def _may_correct(self, t: _Track, kind: str, now: float) -> bool:
        return now >= t.next_correction.get(kind, 0.0)

    def _corrected(self, t: _Track, kind: str, now: float, actions: list, hwnd: int):
        n = t.corrections.get(kind, 0) + 1
        if n >= self.policy.max_corrections:
            t.corrections[kind] = 0
            t.next_correction[kind] = now + self.policy.giveup_backoff
            actions.append(Action("log", hwnd=hwnd, reason=f"{kind} correction not converging; "
                                  f"backing off {self.policy.giveup_backoff:.0f}s"))
        else:
            t.corrections[kind] = n
            t.next_correction[kind] = now + self.policy.correction_interval

    @staticmethod
    def _converged(t: _Track, kind: str):
        t.corrections.pop(kind, None)

    # main entry ------------------------------------------------------------------
    def step(self, now: float, wins: list[WinWin], xs: list[XSide],
             app_for: Callable[[WinWin], str | None] = lambda w: None,
             agent_pid: int = 0, extra_hwnds=()) -> StepResult:
        """extra_hwnds: live Windows windows that `list` cannot see (the toast host window);
        their X windows are somebody else's business, not ghosts."""
        P, C = self.policy, self.cal
        actions: list[Action] = []
        links: list[Link] = []
        all_hwnds = {w.hwnd for w in wins} | {h for h in extra_hwnds if h}

        # 1. index X windows by link key
        x_by_hwnd: dict[int, XSide] = {}
        keyless: list[XSide] = []
        for x in xs:
            h = hwnd_from_wm_class(x.res_name, x.res_class)
            if h is None:
                keyless.append(x)
                continue
            prev = x_by_hwnd.get(h)
            if prev is None or (x.visible and not prev.visible):
                x_by_hwnd[h] = x

        # 2. ghosts: X windows whose HWND no longer exists on Windows
        ghosts = []
        live_xids = {x.xid for x in xs}
        for h, x in x_by_hwnd.items():
            if h in all_hwnds or not x.visible:
                self.ghost_since.pop(x.xid, None)
                if x.visible:
                    self.withdrawn.discard(x.xid)
                continue
            since = self.ghost_since.setdefault(x.xid, now)
            ghosts.append(x.xid)
            if now - since >= P.ghost_after and x.xid not in self.withdrawn:
                actions.append(Action("withdraw", hwnd=h, xid=x.xid,
                                      reason=f"HWND gone for {now - since:.1f}s"))
                self.withdrawn.add(x.xid)
        for xid in list(self.ghost_since):
            if xid not in live_xids:
                del self.ghost_since[xid]
        self.withdrawn &= live_xids

        # 3. fallback link (title + geometry) for windows without a RAIL class
        pres = [w for w in wins if presentable(w, agent_pid)]
        fallback: dict[int, XSide] = {}
        if keyless:
            for w in pres:
                if w.hwnd in x_by_hwnd:
                    continue
                wr = win_rect(w, C)
                cands = [x for x in keyless if x.title == w.title and x.xid not in
                         {f.xid for f in fallback.values()}
                         and _close(x_to_win_rect(x, C), wr, max(C.tolerance, 16))]
                if len(cands) == 1:
                    fallback[w.hwnd] = cands[0]

        # 4. per presentable window
        for w in pres:
            t = self.tracks.get(w.hwnd)
            if t is None:
                t = self.tracks[w.hwnd] = _Track(first_seen=now)
            x = x_by_hwnd.get(w.hwnd) or fallback.get(w.hwnd)
            app = app_for(w)
            wr = win_rect(w, C)
            frame = (w.fx, w.fy, w.fw, w.fh)
            if x is None or not x.visible:
                if t.unlinked_since is None:
                    t.unlinked_since = now
                issue = "no-x-window" if x is None else "x-window-hidden"
                if (x is not None and w.state == "minimized" and not t.unhidden
                        and now - t.unlinked_since >= P.refresh_after):
                    # A window that is minimized when the RDP client (re)connects gets an X
                    # window that FreeRDP never maps: no taskbar entry, no way to reach it.
                    # Restore it in Windows so that it is presented again.
                    t.unhidden = True
                    actions.append(Action("show", hwnd=w.hwnd, xid=x.xid, args=("restore",),
                                          reason="minimized in Windows without a presented X window"))
                    t.next_refresh = max(t.next_refresh, now + P.refresh_after)
                if now - t.unlinked_since >= P.refresh_after and now >= t.next_refresh:
                    if t.refresh_count < P.max_refresh:
                        actions.append(Action("refresh", hwnd=w.hwnd,
                                              reason=f"{issue} for {now - t.unlinked_since:.1f}s"))
                        t.next_refresh = now + P.refresh_backoff[min(t.refresh_count,
                                                                     len(P.refresh_backoff) - 1)]
                        t.refresh_count += 1
                    elif not t.refresh_gave_up:
                        t.refresh_gave_up = True
                        actions.append(Action("log", hwnd=w.hwnd,
                                              reason=f"{issue} after {P.max_refresh} refreshes; giving up"))
                links.append(Link(w.hwnd, x.xid if x else None, w.title, w.exe, app, w.state,
                                  x.state if x else None, wr, (x.x, x.y, x.w, x.h) if x else None,
                                  None, frame, [issue]))
                continue

            t.unlinked_since = None
            t.refresh_count, t.refresh_gave_up, t.next_refresh = 0, False, 0.0
            t.unhidden = False
            issues: list[str] = []
            xr = (x.x, x.y, x.w, x.h)
            xr_w = x_to_win_rect(x, C)

            # desktop-file property (task manager grouping / icon)
            if app and P.desktop_file_mode != "off" and x.desktop_file != app:
                d = t.desktop_set
                if d is None or d[0] != x.xid or d[1] != app or now - d[2] > 30:
                    actions.append(Action("set_desktop_file", hwnd=w.hwnd, xid=x.xid, args=(app,),
                                          reason="task-manager association"))
                    t.desktop_set = (x.xid, app, now)

            managed = not x.override_redirect
            if (managed and P.desktop_file_mode != "off" and wants_taskbar(w) and t.taskbar_fixed != x.xid
                    and (x.skip_taskbar or x.window_type == "_NET_WM_WINDOW_TYPE_DIALOG")):
                actions.append(Action("x_taskbar", hwnd=w.hwnd, xid=x.xid,
                                      reason="app window marked dialog/skip-taskbar by FreeRDP"))
                t.taskbar_fixed = x.xid
                t.x_acted_until = now + P.settle + 1.0
            # Which side changed last decides the direction of a correction.  RAIL
            # forwards most changes itself; what it misses (e.g. a Windows-side restore
            # of an iconified X window, or WM placement of an unfocused window) is
            # pushed by us.  Unknown origin -> Linux (user intent) wins.
            xs_state = x.state
            ours = now < t.x_acted_until
            if t.prev_x_state is not None and xs_state != t.prev_x_state and not ours:
                t.state_auth = "x"
            elif t.prev_w_state is not None and w.state != t.prev_w_state:
                t.state_auth = "w"
            t.prev_x_state, t.prev_w_state = xs_state, w.state
            if managed and P.state_mode != "off" and xs_state != w.state:
                issues.append("state")
                key = (xs_state, w.state)
                if t.state_since is None or t.state_target != key:
                    t.state_since, t.state_target = now, key
                elif now - t.state_since >= P.settle and self._may_correct(t, "state", now):
                    if P.state_mode != "apply":
                        actions.append(Action("log", hwnd=w.hwnd, xid=x.xid,
                                              reason=f"state mismatch windows={w.state} x={xs_state}"))
                    elif t.state_auth == "w":
                        actions.append(Action("x_state", hwnd=w.hwnd, xid=x.xid, args=(w.state, xs_state),
                                              reason=f"windows changed to {w.state}, x={xs_state}"))
                        t.state_auth = "x"  # if X refuses, the next attempt goes the other way
                        t.x_acted_until = now + P.settle + 1.0
                    else:
                        how = {"minimized": "minimize", "maximized": "maximize", "normal": "restore"}[xs_state]
                        actions.append(Action("show", hwnd=w.hwnd, xid=x.xid, args=(how,),
                                              reason=f"windows={w.state} x={xs_state}"))
                        t.state_auth = "w"  # if Windows refuses, adopt its state on X next time
                    self._corrected(t, "state", now, actions, w.hwnd)
            else:
                t.state_since = t.state_target = None
                self._converged(t, "state")

            # geometry: only for normal windows, only when both sides are at rest
            x_moved = t.last_x_rect is not None and not _close(t.last_x_rect, xr, 1)
            w_moved = t.last_w_rect is not None and not _close(t.last_w_rect, wr, 1)
            if x_moved and not ours:
                t.geom_auth = "x"
            elif w_moved:
                t.geom_auth = "w"
            stable = t.last_x_rect is not None and t.last_w_rect is not None and not x_moved and not w_moved
            t.last_x_rect, t.last_w_rect = xr, wr
            if t.linked is None or t.linked[0] != x.xid:
                t.linked = (x.xid, now)
            # A window without a sizing border (dialog) is never resized: it does not lay its
            # controls out again, and the RDP client presents it as either its DWM frame or its
            # full window rect.  Only its position is compared, against whichever of the two
            # rects the X window shows, and only its position is corrected.
            fixed = not (w.style & WS_THICKFRAME)
            if fixed:
                ref = fixed_ref_rect(w, xr_w, C)
                differs = not any(_close(xr_w[:2], r[:2], C.tolerance) for r in fixed_rects(w))
                x_target = (*win_to_x_rect(ref, C)[:2], xr[2], xr[3])
            else:
                ref = wr
                differs = not _close(xr_w, wr, C.tolerance)
                x_target = win_to_x_rect(wr, C)
            mismatch = (managed and P.geometry_mode != "off" and w.state == "normal"
                        and xs_state == "normal" and x.mapped and differs)
            if (mismatch and P.geometry_mode == "apply" and t.snapped != x.xid
                    and now - t.linked[1] <= P.snap_window and _close(xr[:2], (0, 0), C.tolerance)
                    and not _close(xr_w[:2], ref[:2], P.snap_min)):
                # FreeRDP sometimes leaves a new window (typically a dialog) at the root origin
                # although Windows placed it elsewhere: it is drawn top-left while input already
                # goes to the Windows position.  Nobody can have moved it there yet: don't wait.
                issues.append("geometry")
                t.snapped = x.xid
                actions.append(Action("x_move", hwnd=w.hwnd, xid=x.xid, args=x_target,
                                      reason=f"new window left at the origin, windows={ref} x->win={xr_w}"))
                t.geom_since = None
                t.x_acted_until = now + P.settle + 1.0
                self._corrected(t, "geometry", now, actions, w.hwnd)
            elif mismatch:
                issues.append("geometry")
                if not stable:
                    t.geom_since = None  # being dragged/resized: don't fight the user
                elif t.geom_since is None:
                    t.geom_since = now
                elif now - t.geom_since >= P.settle and self._may_correct(t, "geometry", now):
                    if P.geometry_mode != "apply":
                        if t.geom_logged != (wr, xr_w):
                            t.geom_logged = (wr, xr_w)
                            actions.append(Action("log", hwnd=w.hwnd, xid=x.xid,
                                                  reason=f"geometry mismatch (log-only) windows={wr} "
                                                         f"x->win={xr_w} x={xr}"))
                    elif t.geom_auth == "w":
                        actions.append(Action("x_move", hwnd=w.hwnd, xid=x.xid, args=x_target,
                                              reason=f"windows moved to {ref}, x->win={xr_w}"))
                        t.geom_auth = "x"
                        t.x_acted_until = now + P.settle + 1.0
                        self._corrected(t, "geometry", now, actions, w.hwnd)
                    else:
                        if fixed:   # shift by the offset, the Windows size untouched
                            args = (w.x + xr_w[0] - ref[0], w.y + xr_w[1] - ref[1], w.w, w.h)
                        else:
                            args = win_to_move_args(xr_w, w, C)
                        actions.append(Action("move", hwnd=w.hwnd, xid=x.xid, args=args,
                                              reason=f"windows={wr} x={xr_w}"))
                        t.geom_auth = "w"  # Windows may clamp (min size): then X adopts its rect
                        self._corrected(t, "geometry", now, actions, w.hwnd)
            else:
                t.geom_since = None
                self._converged(t, "geometry")

            # titles: RAIL owns them, just note
            if x.title and x.title != w.title and x.title != "RdpRailWindow":
                issues.append("title")
                if t.title_logged != (w.title, x.title):
                    t.title_logged = (w.title, x.title)
                    actions.append(Action("log", hwnd=w.hwnd, xid=x.xid,
                                          reason=f"title differs windows={w.title!r} x={x.title!r}"))
            links.append(Link(w.hwnd, x.xid, w.title, w.exe, app, w.state, xs_state, wr, xr,
                              xr_w, frame, issues))

        # 5. popups FreeRDP mapped but never placed.  Menus and flyouts of WinUI apps
        # (PopupWindowSiteBridge) get an override-redirect X window that stays 1x1 at the
        # origin while Windows has the real rect: invisible.  No WM is involved and they are
        # short-lived, so configure the X window directly and at once.
        by_hwnd = {w.hwnd: w for w in wins}
        unplaced = {}
        for h, x in x_by_hwnd.items():
            w = by_hwnd.get(h)
            if (w is not None and x.mapped and x.override_redirect
                    and not w.cloaked and w.state != "minimized"):
                wr = win_rect(w, C)
                # the client doesn't move such a window either when it is shown again
                # elsewhere: once placed by us, its geometry stays ours to keep
                if wr[2] > 1 and wr[3] > 1 and (x.w <= 1 or x.h <= 1 or (
                        x.xid in self.placed and not _close(x_to_win_rect(x, C), wr, C.tolerance))):
                    unplaced[x.xid] = (h, wr)
        # the count survives a placement that held for a while (a slow revert must not become
        # an endless fight) and starts over once the popup is unmapped or gone
        shown = {x.xid for x in xs if x.mapped and x.override_redirect}
        for xid in list(self.popups):
            if xid not in shown:
                del self.popups[xid]
        self.placed &= {x.xid for x in xs}
        if P.geometry_mode != "off":
            for xid, (h, wr) in unplaced.items():
                st = self.popups.setdefault(xid, [0, False, wr])
                if st[2] != wr:        # Windows moved it: not a revert of our placement
                    st[:] = [0, False, wr]
                if P.geometry_mode != "apply":
                    if not st[1]:
                        st[1] = True
                        actions.append(Action("log", hwnd=h, xid=xid,
                                              reason=f"popup not placed (log-only) windows={wr}"))
                elif st[0] < P.max_corrections:
                    st[0] += 1
                    self.placed.add(xid)
                    actions.append(Action("x_place", hwnd=h, xid=xid, args=win_to_x_rect(wr, C),
                                          reason=f"popup left unplaced by the RDP client, windows={wr}"))
                elif not st[1]:
                    st[1] = True
                    actions.append(Action("log", hwnd=h, xid=xid,
                                          reason="popup placement not sticking; giving up"))

        # 6. prune state for vanished windows
        for h in list(self.tracks):
            if h not in all_hwnds:
                del self.tracks[h]
        used = {l.xid for l in links if l.xid}
        extra = {x_by_hwnd[h].xid for h in extra_hwnds if h in x_by_hwnd}
        unlinked_x = [x.xid for x in xs if x.xid not in used and x.visible and x.xid not in ghosts
                      and x.xid not in extra]
        return StepResult(links, actions, len(pres), ghosts, unlinked_x)
