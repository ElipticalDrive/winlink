"""Minimal Xlib access via ctypes (python-xlib is not available).

Provides just what winlink needs: enumerate the X11 windows that belong to the
FreeRDP RemoteApp client, read their geometry/state/title, set the KDE
desktop-file property on them, and withdraw stale ("ghost") windows.

All calls go through one Display connection per `X11` instance; use an instance
from a single thread.  X protocol errors (e.g. BadWindow because a window
vanished between two calls) are captured by a process-wide error handler and
turned into `None` results instead of aborting the process.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import threading
from ctypes import (POINTER, Structure, byref, c_char_p, c_int, c_long, c_uint,
                    c_ubyte, c_ulong, c_void_p)
from dataclasses import dataclass, field

Window = c_ulong
Atom = c_ulong

AnyPropertyType = 0
XA_CARDINAL = 6
XA_STRING = 31
XA_WINDOW = 33
PropModeReplace = 0
IsViewable = 2
WithdrawnState, NormalState, IconicState = 0, 1, 3
InputOutput = 1


class XClassHint(Structure):
    _fields_ = [("res_name", c_void_p), ("res_class", c_void_p)]


class XWindowAttributes(Structure):
    _fields_ = [
        ("x", c_int), ("y", c_int), ("width", c_int), ("height", c_int),
        ("border_width", c_int), ("depth", c_int), ("visual", c_void_p),
        ("root", Window), ("class_", c_int), ("bit_gravity", c_int),
        ("win_gravity", c_int), ("backing_store", c_int),
        ("backing_planes", c_ulong), ("backing_pixel", c_ulong),
        ("save_under", c_int), ("colormap", c_ulong), ("map_installed", c_int),
        ("map_state", c_int), ("all_event_masks", c_long),
        ("your_event_mask", c_long), ("do_not_propagate_mask", c_long),
        ("override_redirect", c_int), ("screen", c_void_p),
    ]


class XSetWindowAttributes(Structure):
    _fields_ = [("background_pixmap", c_ulong), ("background_pixel", c_ulong),
                ("border_pixmap", c_ulong), ("border_pixel", c_ulong),
                ("bit_gravity", c_int), ("win_gravity", c_int), ("backing_store", c_int),
                ("backing_planes", c_ulong), ("backing_pixel", c_ulong), ("save_under", c_int),
                ("event_mask", c_long), ("do_not_propagate_mask", c_long),
                ("override_redirect", c_int), ("colormap", c_ulong), ("cursor", c_ulong)]


CWOverrideRedirect = 1 << 9


class XClientMessageEvent(Structure):
    _fields_ = [("type", c_int), ("serial", c_ulong), ("send_event", c_int),
                ("display", c_void_p), ("window", Window), ("message_type", Atom),
                ("format", c_int), ("data", c_long * 5), ("_pad", c_long * 12)]


ClientMessage = 33
ButtonPress = 4
ButtonPressMask, ButtonReleaseMask = 1 << 2, 1 << 3
AnyModifier = 1 << 15
GrabModeAsync = 1


class XButtonEvent(Structure):
    _fields_ = [("type", c_int), ("serial", c_ulong), ("send_event", c_int),
                ("display", c_void_p), ("window", Window), ("root", Window),
                ("subwindow", Window), ("time", c_ulong), ("x", c_int), ("y", c_int),
                ("x_root", c_int), ("y_root", c_int), ("state", c_uint), ("button", c_uint),
                ("same_screen", c_int), ("_pad", c_long * 16)]   # XEvent is 24 longs
SubstructureRedirectMask = 1 << 20
SubstructureNotifyMask = 1 << 19


class XErrorEvent(Structure):
    _fields_ = [("type", c_int), ("display", c_void_p), ("resourceid", c_ulong),
                ("serial", c_ulong), ("error_code", c_ubyte),
                ("request_code", c_ubyte), ("minor_code", c_ubyte)]


class X11Error(RuntimeError):
    pass


_lib = None
_lib_lock = threading.Lock()
_errors = threading.local()
_ERROR_HANDLER_T = ctypes.CFUNCTYPE(c_int, c_void_p, POINTER(XErrorEvent))


def _on_x_error(_dpy, ev):  # never raise from a C callback
    try:
        _errors.last = (ev.contents.error_code, ev.contents.request_code)
    except Exception:
        pass
    return 0


_error_handler = _ERROR_HANDLER_T(_on_x_error)


def _load():
    global _lib
    with _lib_lock:
        if _lib is not None:
            return _lib
        name = ctypes.util.find_library("X11") or "libX11.so.6"
        lib = ctypes.CDLL(name)
        lib.XInitThreads.restype = c_int
        lib.XInitThreads()
        lib.XOpenDisplay.argtypes = [c_char_p]
        lib.XOpenDisplay.restype = c_void_p
        lib.XCloseDisplay.argtypes = [c_void_p]
        lib.XDefaultRootWindow.argtypes = [c_void_p]
        lib.XDefaultRootWindow.restype = Window
        lib.XDefaultScreen.argtypes = [c_void_p]
        lib.XDefaultScreen.restype = c_int
        lib.XDisplayWidth.argtypes = [c_void_p, c_int]
        lib.XDisplayHeight.argtypes = [c_void_p, c_int]
        lib.XInternAtom.argtypes = [c_void_p, c_char_p, c_int]
        lib.XInternAtom.restype = Atom
        lib.XGetAtomName.argtypes = [c_void_p, Atom]
        lib.XGetAtomName.restype = c_void_p
        lib.XFree.argtypes = [c_void_p]
        lib.XGetWindowProperty.argtypes = [
            c_void_p, Window, Atom, c_long, c_long, c_int, Atom,
            POINTER(Atom), POINTER(c_int), POINTER(c_ulong), POINTER(c_ulong),
            POINTER(c_void_p)]
        lib.XGetWindowProperty.restype = c_int
        lib.XChangeProperty.argtypes = [c_void_p, Window, Atom, Atom, c_int, c_int,
                                        c_void_p, c_int]
        lib.XDeleteProperty.argtypes = [c_void_p, Window, Atom]
        lib.XQueryTree.argtypes = [c_void_p, Window, POINTER(Window), POINTER(Window),
                                   POINTER(POINTER(Window)), POINTER(c_uint)]
        lib.XQueryTree.restype = c_int
        lib.XGetClassHint.argtypes = [c_void_p, Window, POINTER(XClassHint)]
        lib.XGetClassHint.restype = c_int
        lib.XSetClassHint.argtypes = [c_void_p, Window, POINTER(XClassHint)]
        lib.XGetWindowAttributes.argtypes = [c_void_p, Window, POINTER(XWindowAttributes)]
        lib.XGetWindowAttributes.restype = c_int
        lib.XTranslateCoordinates.argtypes = [c_void_p, Window, Window, c_int, c_int,
                                              POINTER(c_int), POINTER(c_int), POINTER(Window)]
        lib.XTranslateCoordinates.restype = c_int
        lib.XWithdrawWindow.argtypes = [c_void_p, Window, c_int]
        lib.XWithdrawWindow.restype = c_int
        lib.XCreateSimpleWindow.argtypes = [c_void_p, Window, c_int, c_int, c_uint, c_uint,
                                            c_uint, c_ulong, c_ulong]
        lib.XCreateSimpleWindow.restype = Window
        lib.XMapWindow.argtypes = [c_void_p, Window]
        lib.XMapRaised.argtypes = [c_void_p, Window]
        lib.XUnmapWindow.argtypes = [c_void_p, Window]
        lib.XMoveResizeWindow.argtypes = [c_void_p, Window, c_int, c_int, c_uint, c_uint]
        lib.XChangeWindowAttributes.argtypes = [c_void_p, Window, c_ulong, c_void_p]
        lib.XGrabButton.argtypes = [c_void_p, c_uint, c_uint, Window, c_int, c_uint, c_int, c_int,
                                    Window, c_ulong]
        lib.XPending.argtypes = [c_void_p]
        lib.XPending.restype = c_int
        lib.XNextEvent.argtypes = [c_void_p, c_void_p]
        lib.XConnectionNumber.argtypes = [c_void_p]
        lib.XConnectionNumber.restype = c_int
        lib.XDestroyWindow.argtypes = [c_void_p, Window]
        lib.XStoreName.argtypes = [c_void_p, Window, c_char_p]
        lib.XSendEvent.argtypes = [c_void_p, Window, c_int, c_long, c_void_p]
        lib.XSendEvent.restype = c_int
        lib.XFlush.argtypes = [c_void_p]
        lib.XSync.argtypes = [c_void_p, c_int]
        lib.XResourceManagerString.argtypes = [c_void_p]
        lib.XResourceManagerString.restype = c_char_p
        lib.XSetErrorHandler.argtypes = [_ERROR_HANDLER_T]
        lib.XSetErrorHandler.restype = c_void_p
        lib.XSetErrorHandler(_error_handler)
        _lib = lib
        return lib


@dataclass
class XWin:
    """Snapshot of one X11 top-level window as seen on the Linux side."""
    xid: int
    res_name: str = ""
    res_class: str = ""
    pid: int = 0
    title: str = ""
    x: int = 0          # absolute (root) position of the window's own origin
    y: int = 0
    w: int = 0
    h: int = 0
    mapped: bool = False          # map_state == IsViewable
    wm_state: int = WithdrawnState  # ICCCM WM_STATE (0 withdrawn, 1 normal, 3 iconic)
    net_state: list = field(default_factory=list)  # _NET_WM_STATE atom names
    override_redirect: bool = False
    desktop_file: str = ""        # current _KDE_NET_WM_DESKTOP_FILE
    window_type: str = ""         # first _NET_WM_WINDOW_TYPE atom name

    @property
    def iconic(self) -> bool:
        return self.wm_state == IconicState or "_NET_WM_STATE_HIDDEN" in self.net_state

    @property
    def maximized(self) -> bool:
        return ("_NET_WM_STATE_MAXIMIZED_VERT" in self.net_state
                and "_NET_WM_STATE_MAXIMIZED_HORZ" in self.net_state)

    @property
    def visible(self) -> bool:
        """Presented to the user in some form (mapped, or managed-but-iconic)."""
        return self.mapped or self.wm_state == IconicState

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["iconic"], d["maximized"] = self.iconic, self.maximized
        return d


class X11:
    """One Xlib display connection."""

    def __init__(self, display: str | None = None):
        self.lib = _load()
        name = display if display is not None else os.environ.get("DISPLAY")
        if not name:
            raise X11Error("DISPLAY is not set (winlink needs an X11/XWayland display)")
        self.dpy = self.lib.XOpenDisplay(name.encode())
        if not self.dpy:
            raise X11Error(f"cannot open X display {name!r}")
        self.display_name = name
        self.screen = self.lib.XDefaultScreen(self.dpy)
        self.root = self.lib.XDefaultRootWindow(self.dpy)
        self._atoms: dict[str, int] = {}
        self._atom_names: dict[int, str] = {}
        self._class_cache: dict[int, tuple[str, str]] = {}

    # -- lifecycle -----------------------------------------------------------
    def close(self):
        if self.dpy:
            self.lib.XCloseDisplay(self.dpy)
            self.dpy = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _reset_err(self):
        _errors.last = None

    def _had_err(self) -> bool:
        return getattr(_errors, "last", None) is not None

    # -- atoms ---------------------------------------------------------------
    def atom(self, name: str) -> int:
        a = self._atoms.get(name)
        if a is None:
            a = self.lib.XInternAtom(self.dpy, name.encode(), 0)
            self._atoms[name] = a
            self._atom_names[a] = name
        return a

    def atom_name(self, atom: int) -> str:
        n = self._atom_names.get(atom)
        if n is None:
            p = self.lib.XGetAtomName(self.dpy, atom)
            n = ctypes.string_at(p).decode("latin-1") if p else f"#{atom}"
            if p:
                self.lib.XFree(p)
            self._atom_names[atom] = n
        return n

    # -- properties ----------------------------------------------------------
    def get_property(self, win: int, prop: str, req_type: int = AnyPropertyType,
                     max_len: int = 1 << 20):
        """Return (type_atom, format, bytes|list[int]) or None if absent/error."""
        actual_type, actual_fmt = Atom(), c_int()
        nitems, after, data = c_ulong(), c_ulong(), c_void_p()
        self._reset_err()
        st = self.lib.XGetWindowProperty(self.dpy, win, self.atom(prop), 0, max_len, 0,
                                         req_type, byref(actual_type), byref(actual_fmt),
                                         byref(nitems), byref(after), byref(data))
        if st != 0 or self._had_err():
            return None
        try:
            if not data.value or actual_type.value == 0:
                return None
            n, fmt = nitems.value, actual_fmt.value
            if fmt == 8:
                val = ctypes.string_at(data.value, n)
            elif fmt == 16:
                val = list((ctypes.c_ushort * n).from_address(data.value))
            else:  # format 32 is returned as C longs
                val = [v & 0xFFFFFFFF for v in (c_ulong * n).from_address(data.value)]
            return actual_type.value, fmt, val
        finally:
            if data.value:
                self.lib.XFree(data)

    def get_cardinals(self, win: int, prop: str) -> list[int] | None:
        r = self.get_property(win, prop)
        return r[2] if r and r[1] == 32 else None

    def get_text(self, win: int, prop: str) -> str | None:
        r = self.get_property(win, prop)
        if not r or r[1] != 8:
            return None
        enc = "utf-8" if r[0] == self.atom("UTF8_STRING") else "latin-1"
        return r[2].decode(enc, "replace")

    def set_utf8(self, win: int, prop: str, value: str) -> bool:
        data = value.encode()
        buf = ctypes.create_string_buffer(data, len(data))
        self._reset_err()
        self.lib.XChangeProperty(self.dpy, win, self.atom(prop), self.atom("UTF8_STRING"), 8,
                                 PropModeReplace, buf, len(data))
        self.lib.XSync(self.dpy, 0)
        return not self._had_err()

    def delete_property(self, win: int, prop: str):
        self.lib.XDeleteProperty(self.dpy, win, self.atom(prop))
        self.lib.XFlush(self.dpy)

    # -- tree / attributes ---------------------------------------------------
    def children(self, win: int) -> list[int]:
        root, parent = Window(), Window()
        kids, n = POINTER(Window)(), c_uint()
        self._reset_err()
        if not self.lib.XQueryTree(self.dpy, win, byref(root), byref(parent), byref(kids), byref(n)):
            return []
        try:
            return [kids[i] for i in range(n.value)]
        finally:
            if kids:
                self.lib.XFree(kids)

    def forget_classes(self):
        """Drop cached WM_CLASS values: a restarted client gets the same window ids again."""
        self._class_cache.clear()

    def class_hint(self, win: int, cached: bool = True) -> tuple[str, str] | None:
        if cached and win in self._class_cache:
            return self._class_cache[win]
        h = XClassHint()
        self._reset_err()
        if not self.lib.XGetClassHint(self.dpy, win, byref(h)) or self._had_err():
            res = None
        else:
            name = ctypes.string_at(h.res_name).decode("latin-1") if h.res_name else ""
            cls = ctypes.string_at(h.res_class).decode("latin-1") if h.res_class else ""
            for p in (h.res_name, h.res_class):
                if p:
                    self.lib.XFree(p)
            res = (name, cls)
        if res is not None:
            self._class_cache[win] = res
        return res

    def attributes(self, win: int) -> XWindowAttributes | None:
        a = XWindowAttributes()
        self._reset_err()
        if not self.lib.XGetWindowAttributes(self.dpy, win, byref(a)) or self._had_err():
            return None
        return a

    def root_position(self, win: int) -> tuple[int, int] | None:
        x, y, child = c_int(), c_int(), Window()
        self._reset_err()
        if not self.lib.XTranslateCoordinates(self.dpy, win, self.root, 0, 0,
                                              byref(x), byref(y), byref(child)) or self._had_err():
            return None
        return x.value, y.value

    def screen_size(self) -> tuple[int, int]:
        return (self.lib.XDisplayWidth(self.dpy, self.screen),
                self.lib.XDisplayHeight(self.dpy, self.screen))

    def workarea(self) -> tuple[int, int, int, int] | None:
        v = self.get_cardinals(self.root, "_NET_WORKAREA")
        if not v or len(v) < 4:
            return None
        cur = (self.get_cardinals(self.root, "_NET_CURRENT_DESKTOP") or [0])[0]
        i = 4 * cur if len(v) >= 4 * (cur + 1) else 0
        return tuple(v[i:i + 4])

    def xresource(self, key: str) -> str | None:
        """Value from the RESOURCE_MANAGER string (e.g. 'Xft.dpi')."""
        s = self.lib.XResourceManagerString(self.dpy)
        if not s:
            return None
        for line in s.decode("utf-8", "replace").splitlines():
            k, _, v = line.partition(":")
            if k.strip() == key:
                return v.strip()
        return None

    # -- window enumeration --------------------------------------------------
    def candidate_windows(self) -> list[int]:
        """Managed clients plus direct root children (override-redirect popups)."""
        seen, out = set(), []
        for w in (self.get_cardinals(self.root, "_NET_CLIENT_LIST") or []) + self.children(self.root):
            if w not in seen:
                seen.add(w)
                out.append(w)
        live = set(out)
        for k in list(self._class_cache):
            if k not in live:
                del self._class_cache[k]
        return out

    def describe(self, win: int, hint: tuple[str, str] | None = None) -> XWin | None:
        """Full snapshot of one window, or None if it vanished."""
        hint = hint or self.class_hint(win)
        a = self.attributes(win)
        if a is None:
            return None
        pos = self.root_position(win)
        if pos is None:
            return None
        title = self.get_text(win, "_NET_WM_NAME")
        if title is None:
            title = self.get_text(win, "WM_NAME") or ""
        ws = self.get_cardinals(win, "WM_STATE")
        net = self.get_cardinals(win, "_NET_WM_STATE") or []
        pid = self.get_cardinals(win, "_NET_WM_PID")
        return XWin(
            xid=win, res_name=hint[0] if hint else "", res_class=hint[1] if hint else "",
            pid=pid[0] if pid else 0, title=title, x=pos[0], y=pos[1],
            w=a.width, h=a.height, mapped=a.map_state == IsViewable,
            wm_state=ws[0] if ws else WithdrawnState,
            net_state=[self.atom_name(n) for n in net],
            override_redirect=bool(a.override_redirect),
            desktop_file=self.get_text(win, "_KDE_NET_WM_DESKTOP_FILE") or "",
            window_type=next((self.atom_name(t) for t in (self.get_cardinals(win, "_NET_WM_WINDOW_TYPE") or [])), ""),
        )

    def windows_matching(self, pred) -> list[XWin]:
        """Describe every candidate window whose (res_name, res_class) satisfies pred."""
        out = []
        for w in self.candidate_windows():
            hint = self.class_hint(w)
            if hint is None or not pred(hint):
                continue
            d = self.describe(w, hint)
            if d is not None:
                out.append(d)
        return out

    # -- actions -------------------------------------------------------------
    def withdraw(self, win: int) -> bool:
        """Unmap + tell the WM to forget the window (does not kill the client)."""
        self._reset_err()
        self.lib.XWithdrawWindow(self.dpy, win, self.screen)
        self.lib.XSync(self.dpy, 0)
        return not self._had_err()

    def map_raised(self, win: int) -> bool:
        self._reset_err()
        self.lib.XMapRaised(self.dpy, win)
        self.lib.XSync(self.dpy, 0)
        return not self._had_err()

    def unmap(self, win: int) -> bool:
        """Unmap only (for override-redirect windows, which the WM does not manage)."""
        self._reset_err()
        self.lib.XUnmapWindow(self.dpy, win)
        self.lib.XSync(self.dpy, 0)
        return not self._had_err()

    def move_resize(self, win: int, x: int, y: int, w: int, h: int) -> bool:
        """Configure the window directly (XMoveResizeWindow).  For override-redirect windows,
        which no WM manages; on a managed window the WM intercepts this (use request_moveresize)."""
        self._reset_err()
        self.lib.XMoveResizeWindow(self.dpy, win, x, y, max(1, w), max(1, h))
        self.lib.XSync(self.dpy, 0)
        return not self._had_err()

    # -- pointer buttons on another client's window ---------------------------------
    def grab_button(self, win: int, button: int = 3) -> bool:
        """Passive grab: presses of `button` on `win` come to this connection, not its owner."""
        self._reset_err()
        self.lib.XGrabButton(self.dpy, button, AnyModifier, win, 0,
                             ButtonPressMask | ButtonReleaseMask, GrabModeAsync, GrabModeAsync, 0, 0)
        self.lib.XSync(self.dpy, 0)
        return not self._had_err()

    def fileno(self) -> int:
        return self.lib.XConnectionNumber(self.dpy)

    def button_presses(self) -> list[tuple[int, int, int, int]]:
        """Drain the event queue; (window, button, x_root, y_root) of each button press."""
        out = []
        ev = XButtonEvent()
        while self.lib.XPending(self.dpy) > 0:
            self.lib.XNextEvent(self.dpy, byref(ev))
            if ev.type == ButtonPress:
                out.append((ev.window, ev.button, ev.x_root, ev.y_root))
        return out

    def set_window_type(self, win: int, type_name: str = "_NET_WM_WINDOW_TYPE_NORMAL") -> bool:
        data = (c_ulong * 1)(self.atom(type_name))
        self._reset_err()
        self.lib.XChangeProperty(self.dpy, win, self.atom("_NET_WM_WINDOW_TYPE"), 4,  # XA_ATOM
                                 32, PropModeReplace, data, 1)
        self.lib.XSync(self.dpy, 0)
        return not self._had_err()

    def set_desktop_file(self, win: int, desktop_id: str) -> bool:
        """Tell KDE which .desktop entry a window belongs to (id without suffix)."""
        return self.set_utf8(win, "_KDE_NET_WM_DESKTOP_FILE", desktop_id)

    # -- EWMH requests (what a pager/taskbar would send; used for tests/tools) ----
    def _root_message(self, win: int, msg: str, *data: int) -> bool:
        ev = XClientMessageEvent()
        ev.type, ev.send_event, ev.display, ev.window = ClientMessage, 1, self.dpy, win
        ev.message_type, ev.format = self.atom(msg), 32
        for i, v in enumerate(data[:5]):
            ev.data[i] = v
        self._reset_err()
        self.lib.XSendEvent(self.dpy, self.root, 0,
                            SubstructureRedirectMask | SubstructureNotifyMask, byref(ev))
        self.lib.XSync(self.dpy, 0)
        return not self._had_err()

    def request_moveresize(self, win: int, x: int, y: int, w: int, h: int) -> bool:
        # gravity static(10) | x,y,w,h present (bits 8-11) | source = pager (2 << 12)
        flags = 10 | (0xF << 8) | (2 << 12)
        return self._root_message(win, "_NET_MOVERESIZE_WINDOW", flags, x, y, w, h)

    def request_state(self, win: int, action: int, *props: str) -> bool:
        """action: 0 remove, 1 add, 2 toggle; props: e.g. _NET_WM_STATE_MAXIMIZED_VERT."""
        a = [self.atom(p) for p in props[:2]] + [0, 0]
        return self._root_message(win, "_NET_WM_STATE", action, a[0], a[1], 2)

    def request_maximize(self, win: int, on: bool = True) -> bool:
        return self.request_state(win, 1 if on else 0, "_NET_WM_STATE_MAXIMIZED_VERT",
                                  "_NET_WM_STATE_MAXIMIZED_HORZ")

    def request_iconify(self, win: int) -> bool:
        return self._root_message(win, "WM_CHANGE_STATE", IconicState)

    def request_activate(self, win: int) -> bool:
        return self._root_message(win, "_NET_ACTIVE_WINDOW", 2, 0, 0)

    def request_close(self, win: int) -> bool:
        return self._root_message(win, "_NET_CLOSE_WINDOW", 0, 2)

    # -- test helpers ----------------------------------------------------------
    def create_test_window(self, title: str, res_class: str, x=50, y=50, w=320, h=200,
                           override_redirect: bool = False) -> int:
        win = self.lib.XCreateSimpleWindow(self.dpy, self.root, x, y, w, h, 0, 0, 0xFFFFFF)
        if override_redirect:
            attrs = XSetWindowAttributes(override_redirect=1)
            self.lib.XChangeWindowAttributes(self.dpy, win, CWOverrideRedirect, byref(attrs))
        self.lib.XStoreName(self.dpy, win, title.encode())
        name = ctypes.create_string_buffer(b"winlinktest")
        cls = ctypes.create_string_buffer(res_class.encode())
        hint = XClassHint(ctypes.cast(name, c_void_p), ctypes.cast(cls, c_void_p))
        self.lib.XSetClassHint(self.dpy, win, byref(hint))
        pid = (c_ulong * 1)(os.getpid())
        self.lib.XChangeProperty(self.dpy, win, self.atom("_NET_WM_PID"), XA_CARDINAL, 32,
                                 PropModeReplace, pid, 1)
        self.lib.XMapWindow(self.dpy, win)
        self.lib.XSync(self.dpy, 0)
        return win

    def destroy_window(self, win: int):
        self.lib.XDestroyWindow(self.dpy, win)
        self.lib.XSync(self.dpy, 0)


def display_scale_percent(x: X11 | None = None) -> int:
    """Guess the desktop scale (percent) the Linux session uses for X11 clients.

    Calibration point: KDE with "Apply scaling themselves" publishes Xft.dpi =
    96*scale and gives XWayland physical pixels, so Windows should render at the
    same scale.  Falls back to 100.
    """
    dpi = None
    try:
        own = x is None
        x = x or X11()
        try:
            v = x.xresource("Xft.dpi")
            dpi = float(v) if v else None
        finally:
            if own:
                x.close()
    except (X11Error, ValueError, OSError):
        dpi = None
    if not dpi:
        return 100
    return max(100, min(500, int(round(dpi / 96 * 100 / 5) * 5)))
