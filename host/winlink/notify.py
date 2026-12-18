"""Windows toast notifications on the Linux side, and a block list for them.

Windows shows its notification banners ("toasts") in one window of
ShellExperienceHost.  RAIL presents that window like any other, as an
override-redirect X11 window at the bottom right of the screen.  Three things
about it need help:

  * it lives in a window band the agent's `list` cannot enumerate, and it stays
    "visible" in Windows while it shows nothing.  `ToastBridge` asks the agent
    what the window currently shows (`toasts`) and maps the X window while there
    is a banner and unmaps it otherwise;
  * a right click on a banner is taken by the daemon (passive button grab) and
    opens a small Linux menu: "Block notifications from <app>" / "Dismiss";
  * blocked senders are kept in STATE_DIR/notifications.json.  A banner of a blocked
    sender is not shown, and it is removed in Windows (banner and notification
    centre) as soon as it is seen.  Windows' own per-sender switch is left alone:
    its registry value (Enabled, below Notifications/Settings/<id>) is only copied into
    the notification database, never back, so a sender switched off that way
    could not be switched on again from here.

Which sender a banner belongs to is taken from the registry: the sender with the
newest LastNotificationAddedTime.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import select
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("winlink.daemon")

RECENT_SECONDS = 600        # senders offered in the menu besides the newest one
MENU_TIMEOUT_MS = 20000


# ----------------------------------------------------------------------------
# block list
# ----------------------------------------------------------------------------
class BlockStore:
    """STATE_DIR/notifications.json: {"blocked": {aumid: display name}}"""

    def __init__(self, state_dir: Path):
        self.path = Path(state_dir) / "notifications.json"
        self.blocked: dict[str, str] = {}
        self._mtime = -1.0
        self.reload()

    def reload(self) -> bool:
        try:
            m = self.path.stat().st_mtime
        except OSError:
            m = 0.0
        if m == self._mtime:
            return False
        self._mtime = m
        try:
            d = json.loads(self.path.read_text())
            self.blocked = dict(d.get("blocked") or {}) if isinstance(d, dict) else {}
        except (OSError, ValueError):
            self.blocked = {}
        return True

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, "blocked": self.blocked}, indent=1, sort_keys=True))
        os.replace(tmp, self.path)
        try:
            self._mtime = self.path.stat().st_mtime
        except OSError:
            pass

    def is_blocked(self, aumid: str) -> bool:
        a = aumid.lower()
        return any(k.lower() == a for k in self.blocked)

    def block(self, aumid: str, name: str = ""):
        if not self.is_blocked(aumid):
            self.blocked[aumid] = name or pretty_aumid(aumid)
            self.save()

    def unblock(self, aumid: str) -> bool:
        keys = [k for k in self.blocked if k.lower() == aumid.lower()]
        for k in keys:
            del self.blocked[k]
        if keys:
            self.save()
        return bool(keys)


# ----------------------------------------------------------------------------
# senders
# ----------------------------------------------------------------------------
def pretty_aumid(aumid: str) -> str:
    """A readable name for a sender id nobody has a display name for."""
    a = aumid.replace("/", "\\").rsplit("\\", 1)[-1]
    if "!" in a:                       # packaged: Publisher.App_hash!Entry
        a = a.split("!", 1)[0].split("_", 1)[0].rsplit(".", 1)[-1]
    if a.lower().endswith(".exe"):
        a = a[:-4]
    return a or aumid


def name_from_texts(texts: list[str]) -> str:
    """The app name inside a banner: a short text that the banner's summary sentence
    ("New notification from <app>, <title>, ...") also contains before a comma."""
    for t in texts:
        if 0 < len(t) <= 60 and any(len(o) > len(t) and (t + ",") in o for o in texts):
            return t
    return ""


def sender_names(info: dict, apps: dict | None = None) -> list[dict]:
    """Senders, newest first, each with a display name: the synced app's, the one Windows
    has registered, the one on the banner (newest sender only), or one made from the id."""
    by_aumid = {k.lower(): v.get("name", "") for k, v in (apps or {}).items()}
    senders = sorted(info.get("senders") or [], key=lambda s: -int(s.get("last") or 0))
    shown = name_from_texts(info.get("texts") or [])
    out = []
    for i, s in enumerate(senders):
        aumid = str(s.get("aumid") or "")
        if not aumid:
            continue
        name = (by_aumid.get(aumid.lower()) or s.get("name") or (shown if i == 0 else "")
                or pretty_aumid(aumid))
        out.append({"aumid": aumid, "name": name, "enabled": bool(s.get("enabled", True)),
                    "last": int(s.get("last") or 0)})
    return out


def find_sender(senders: list[dict], query: str, store: BlockStore | None = None) -> dict | None:
    """Exact sender id, else a unique match of the query inside a name or id."""
    q = query.strip().lower()
    pool = list(senders)
    for aumid, name in (store.blocked.items() if store else ()):
        if not any(s["aumid"].lower() == aumid.lower() for s in pool):
            pool.append({"aumid": aumid, "name": name, "enabled": False, "last": 0})
    for s in pool:
        if s["aumid"].lower() == q:
            return s
    hits = [s for s in pool if q in s["name"].lower() or q in s["aumid"].lower()]
    return hits[0] if len(hits) == 1 else None


HOST_ELEMENTS = {"PopupHost", "Popup"}     # what the window keeps while a banner slides out


def showing(info: dict) -> bool:
    """A banner is on screen: the toast window has more in it than its empty popup host."""
    return bool(info.get("hwnd")) and any(t not in HOST_ELEMENTS for t in info.get("texts") or [])


# ----------------------------------------------------------------------------
# actions in the guest
# ----------------------------------------------------------------------------
def clear_command(aumid: str) -> str:
    """Command line that removes a sender's notifications (banner and notification centre)."""
    ps = ("$ProgressPreference='SilentlyContinue';"
          "[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,"
          "ContentType=WindowsRuntime]|Out-Null;"
          "[Windows.UI.Notifications.ToastNotificationManager]::History.Clear('%s')"
          % aumid.replace("'", "''"))
    enc = base64.b64encode(ps.encode("utf-16-le")).decode()
    return f"powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand {enc}"


def clear_sender(agent, aumid: str):
    agent.exec(clear_command(aumid), timeout=60)


def block(agent, store: BlockStore, aumid: str, name: str = ""):
    """Add to the block list and remove what the sender shows now."""
    store.block(aumid, name)
    if agent is not None:
        clear_sender(agent, aumid)


# ----------------------------------------------------------------------------
# the menu (helper process: `winlink notifications menu --at X,Y`)
# ----------------------------------------------------------------------------
def menu_items(info: dict, store: BlockStore, apps: dict | None = None, now_ms: int | None = None) -> list:
    """[(label, action, aumid, name)]: block entries for the banner's sender and other recent
    senders, then dismiss."""
    senders = [s for s in sender_names(info, apps) if not store.is_blocked(s["aumid"])]
    if not senders:
        return []
    now_ms = now_ms if now_ms is not None else max(s["last"] for s in senders)
    newest = senders[0]
    items = [(f"Block notifications from {newest['name']}", "block", newest["aumid"], newest["name"])]
    for s in senders[1:4]:
        if s["last"] and now_ms - s["last"] <= RECENT_SECONDS * 1000:
            items.append((f"Block notifications from {s['name']}", "block", s["aumid"], s["name"]))
    items.append((f"Dismiss ({newest['name']})", "dismiss", newest["aumid"], newest["name"]))
    return items


def popup_menu(labels: list[str], x: int, y: int, title: str = "") -> int | None:
    """Show a context menu at root position (x, y); index of the chosen label or None.

    Tk draws through X11, so under XWayland the menu can be placed at the pointer; a
    Wayland-native toolkit could not do that for a click that happened in another client.
    """
    try:
        import tkinter as tk
    except ImportError:
        return _kdialog_menu(labels, title)
    os.environ.pop("WAYLAND_DISPLAY", None)
    chosen: list[int] = []
    root = tk.Tk()
    root.withdraw()
    m = tk.Menu(root, tearoff=0, font=("sans", 10), relief="flat", borderwidth=1,
                activeborderwidth=0, background="#fcfcfc", foreground="#232629",
                activebackground="#3daee9", activeforeground="#ffffff",
                disabledforeground="#7f8c8d")
    if title:
        m.add_command(label=title, state="disabled")
        m.add_separator()

    def pick(i):
        chosen.append(i)
        root.quit()
    for i, label in enumerate(labels):
        m.add_command(label=label, command=lambda i=i: pick(i))
    m.bind("<Unmap>", lambda _e: root.after(150, root.quit))
    root.after(MENU_TIMEOUT_MS, root.quit)
    root.after(10, lambda: m.tk_popup(x, y))
    root.mainloop()
    try:
        root.destroy()
    except tk.TclError:
        pass
    return chosen[0] if chosen else None


def _kdialog_menu(labels: list[str], title: str) -> int | None:
    argv = ["kdialog", "--title", "winlink", "--menu", title or "Windows notification"]
    for i, label in enumerate(labels):
        argv += [str(i), label]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=120)
        return int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip().isdigit() else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def run_menu(agent, store: BlockStore, apps: dict | None, x: int, y: int) -> str:
    """Ask what to do about the banner on screen and do it.  Returns a line for the log."""
    info = agent.toasts()
    items = menu_items(info, store, apps, int(time.time() * 1000))
    if not items:
        return "no notification sender known"
    i = popup_menu([it[0] for it in items], x, y, "Windows notification")
    if i is None:
        return "menu closed"
    _label, action, aumid, name = items[i]
    if action == "block":
        block(agent, store, aumid, name)
        return f"blocked {name} ({aumid})"
    clear_sender(agent, aumid)
    return f"dismissed {name} ({aumid})"


# ----------------------------------------------------------------------------
# the bridge
# ----------------------------------------------------------------------------
class ToastBridge:
    """One `step()` per second: show the toast X window only while it has a banner, keep
    blocked senders quiet, and open the menu on a right click."""

    def __init__(self, agent, store: BlockStore, x11_factory, menu_command: list[str],
                 clear=clear_sender, spawn=subprocess.Popen):
        self.agent = agent
        self.store = store
        self._x11_factory = x11_factory
        self.menu_command = menu_command
        self._clear = clear
        self._spawn = spawn
        self.x = None
        self.hwnd = 0                      # the toast host window (0 = none / not managed)
        self.cleared: dict[str, int] = {}  # aumid -> `last` of the banner we removed
        self.clearing = False
        self.nudge = None                  # resize in progress, see _fix_size
        self.grabbed: set[tuple[int, int]] = set()   # (generation, xid)
        self.gen = 0
        self._menu = None
        self._stop = threading.Event()
        self._clicks = None

    # -- X ---------------------------------------------------------------------
    def _xwin(self):
        if self.x is None:
            self.x = self._x11_factory()
        want = f"RAIL:{self.hwnd:08X}"
        ws = self.x.windows_matching(lambda h: h[1] == want)
        return ws[0] if ws else None

    def _watch_clicks(self):
        """Own X connection: button presses arrive at once, not with the next step."""
        x = self._x11_factory()
        try:
            seen: set[tuple[int, int]] = set()
            while not self._stop.is_set():
                for g in self.grabbed - seen:
                    if not x.grab_button(g[1], 3):
                        log.warning("notifications: cannot take right clicks on the banner window "
                                    "(%#x): no block menu", g[1])
                    seen.add(g)
                select.select([x.fileno()], [], [], 0.5)
                for _win, button, rx, ry in x.button_presses():
                    if button == 3:
                        self.open_menu(rx, ry)
        except Exception:  # noqa: BLE001 - the menu is a convenience; never take the daemon down
            log.exception("notifications: click watcher failed")
        finally:
            x.close()

    def open_menu(self, x: int, y: int):
        if self._menu is not None and self._menu.poll() is None:
            return
        log.info("notifications: right click on the banner at %d,%d", x, y)
        try:
            self._menu = self._spawn(self.menu_command + ["--at", f"{x},{y}"],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            log.warning("notifications: cannot open the menu: %s", e)

    # -- per second --------------------------------------------------------------
    def step(self):
        self.store.reload()
        info = self.agent.toasts()
        self.hwnd = int(info.get("hwnd") or 0) & 0xFFFFFFFF
        senders = sorted(info.get("senders") or [], key=lambda s: -int(s.get("last") or 0))
        show = showing(info)
        if show and senders:
            a, last = str(senders[0].get("aumid") or ""), int(senders[0].get("last") or 0)
            if self.store.is_blocked(a):
                # Hidden until this banner is gone from Windows; then whatever else is on
                # screen (an older banner of another sender) shows again.
                if self.clearing or self.cleared.get(a) != last:
                    show = False
                if self.cleared.get(a) != last and not self.clearing:
                    self.cleared[a] = last
                    self.clearing = True
                    log.info("notifications: removing a banner of blocked sender %s", a)
                    threading.Thread(target=self._clear_async, args=(a,), name="toast-clear",
                                     daemon=True).start()
        if not self.hwnd:
            return
        xw = self._xwin()
        if xw is None:
            return
        if (self.gen, xw.xid) not in self.grabbed:
            self.grabbed = {(self.gen, xw.xid)}
            if self._clicks is None:
                self._clicks = threading.Thread(target=self._watch_clicks, name="toast-clicks", daemon=True)
                self._clicks.start()
        self._fix_size(xw, show, tuple(int(info.get(k) or 0) for k in "xywh"))
        if show and not xw.mapped:
            log.info("notifications: showing the banner (%s)",
                     name_from_texts(info.get("texts") or []) or "?")
            self.x.map_raised(xw.xid)
        elif not show and xw.mapped:
            self.x.unmap(xw.xid)

    def _fix_size(self, xw, show: bool, r: tuple):
        """The first banner of a new toast window: FreeRDP keeps the 1x1 size the window was
        announced with.  Making it one pixel taller in Windows (and normal again once the X
        window has followed) makes RAIL send the size again.  One change per step: RAIL
        drops a change that is undone at once, and Windows ignores one made too early."""
        n = self.nudge
        if n and (n["key"] != (xw.xid, self.hwnd) or not show):
            n = self.nudge = None
        if not show:
            return
        small = xw.w * 2 < r[2]
        if n is None:
            if not small:
                return
            n = self.nudge = {"key": (xw.xid, self.hwnd), "rect": r, "tries": 0}
            log.info("notifications: banner window is %dx%d instead of %dx%d; resizing it",
                     xw.w, xw.h, r[2], r[3])
        base = n["rect"]
        if r[:3] != base[:3] or n["tries"] >= 8:
            return                      # Windows moved it meanwhile, or it does not help
        if small:
            n["tries"] += 1
            taller = r[3] == base[3]
            self.agent.move(self.hwnd, base[0], base[1], base[2], base[3] + (1 if taller else 0))
        elif r[3] != base[3]:
            self.agent.move(self.hwnd, *base)

    def _clear_async(self, aumid: str):
        try:
            self._clear(self.agent, aumid)
        except Exception as e:  # noqa: BLE001 - tried again with the sender's next banner
            log.warning("notifications: could not remove the banner of %s: %s", aumid, e)
            self.cleared.pop(aumid, None)
        finally:
            self.clearing = False

    def reset(self):
        """The RDP client is gone or new: its X windows (and our grabs on them) with it."""
        self.hwnd = 0
        self.nudge = None
        self.gen += 1
        self.grabbed = set()
        if self.x is not None and hasattr(self.x, "forget_classes"):
            self.x.forget_classes()

    def close(self):
        self._stop.set()
        if self.x is not None:
            self.x.close()
            self.x = None


def menu_argv() -> list[str]:
    from .session import winlink_executable
    return [sys.executable, winlink_executable(), "notifications", "menu"]
