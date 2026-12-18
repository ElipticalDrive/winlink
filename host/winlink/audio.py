"""Per-app volume control for Windows sound, the way Linux apps have it.

All Windows sound reaches the host mixed into one stream (FreeRDP's).  Windows
itself keeps one audio session per app, plus one for its system sounds, each
with its own mute switch and volume.  This module mirrors every such session
group as a *control stream* on the host's PulseAudio/PipeWire server:

  * the stream carries silence; its name, icon and
    `pipewire.access.portal.app_id` (= the app's desktop-file id) make Plasma
    list it in the volume applet and show the speaker button on that app's
    task-manager entry;
  * it is corked unless the app is playing, so the speaker button appears and
    disappears like a Linux app's;
  * mute and volume are kept the same on both sides: a change made in KDE is
    applied to the Windows sessions, a change made in Windows to the stream.

The sound itself still flows through the FreeRDP stream ("Windows (all
sound)").  Wanted state is remembered in STATE_DIR/audio.json and wins over
both sides when a stream (re)appears.

`PulseStreams` is the only part that touches the sound server (libpulse via
ctypes for the streams, `pactl` for reading and setting mute/volume).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("winlink.daemon")

SYSTEM_KEY = "system"
SYSTEM_NAME = "Windows system sounds"
MASTER_APP_ID = "winlink-session"      # on FreeRDP's own stream: matches no task-manager entry
MAX_STREAMS = 24


# ----------------------------------------------------------------------------
# grouping of Windows sessions
# ----------------------------------------------------------------------------
@dataclass
class Group:
    key: str
    name: str
    app_id: str = ""            # desktop-file id ("winlink-<slug>") or ""
    icon: str = ""
    pids: list = field(default_factory=list)
    active: bool = False
    muted: bool = True          # all sessions muted
    volume: int = 0             # loudest session, percent
    states: dict = field(default_factory=dict)   # pid -> (muted, volume)


def _exe_base(path: str) -> str:
    return path.replace("/", "\\").rsplit("\\", 1)[-1]


def group_sessions(sessions: list[dict], index=None, apps: dict | None = None) -> dict[str, Group]:
    """Windows audio sessions -> one Group per app (or exe, or the system sounds)."""
    by_slug = {a["slug"]: a for a in (apps or {}).values()}
    # Always there, so that the system sounds can be muted before the first one plays
    # (Windows drops the session when nothing has played for a while).
    out: dict[str, Group] = {SYSTEM_KEY: Group(SYSTEM_KEY, SYSTEM_NAME, "", "audio-volume-high")}
    for s in sessions:
        if int(s.get("state") or 0) == 2:        # expired
            continue
        pid = int(s.get("pid") or 0)
        if s.get("system"):
            key, name, app_id, icon, pid = SYSTEM_KEY, SYSTEM_NAME, "", "audio-volume-high", 0
        else:
            exe, aumid = str(s.get("exe") or ""), str(s.get("aumid") or "")
            slug = index.slug_for(aumid, exe) if index is not None else None
            if slug:
                app = by_slug.get(slug, {})
                key, name = f"app:{slug}", app.get("name") or slug
                app_id, icon = f"winlink-{slug}", app.get("icon") or ""
            elif exe:
                base = _exe_base(exe)
                key, app_id, icon = f"exe:{base.lower()}", "", ""
                name = base[:-4] if base.lower().endswith(".exe") else base
            else:
                continue
        g = out.get(key)
        if g is None:
            if len(out) >= MAX_STREAMS:
                continue
            g = out[key] = Group(key, name, app_id, icon)
        m, v = bool(s.get("mute")), max(0, min(100, int(s.get("volume") or 0)))
        if pid not in g.states:
            g.pids.append(pid)
        g.states[pid] = (m, v)
        g.active = g.active or int(s.get("state") or 0) == 1
    for g in out.values():
        g.muted = bool(g.states) and all(m for m, _ in g.states.values())
        g.volume = max((v for _, v in g.states.values()), default=100)
    return out


# ----------------------------------------------------------------------------
# wanted state
# ----------------------------------------------------------------------------
class AudioStore:
    """STATE_DIR/audio.json: {"streams": {key: {"muted": bool, "volume": int, "name": str}}}"""

    def __init__(self, state_dir: Path):
        self.path = Path(state_dir) / "audio.json"
        self.streams: dict[str, dict] = {}
        self._mtime = -1.0
        self.reload()

    def reload(self) -> bool:
        """Re-read the file if another process (the CLI) changed it."""
        try:
            m = self.path.stat().st_mtime
        except OSError:
            m = 0.0
        if m == self._mtime:
            return False
        self._mtime = m
        try:
            d = json.loads(self.path.read_text())
            self.streams = dict(d.get("streams") or {}) if isinstance(d, dict) else {}
        except (OSError, ValueError):
            self.streams = {}
        return True

    def get(self, key: str) -> tuple[bool, int] | None:
        e = self.streams.get(key)
        return (bool(e.get("muted")), int(e.get("volume", 100))) if e else None

    def set(self, key: str, state: tuple[bool, int], name: str = "") -> bool:
        old = self.streams.get(key) or {}
        new = {"muted": bool(state[0]), "volume": int(state[1]), "name": name or old.get("name", "")}
        if new == old:
            return False
        self.streams[key] = new
        self.save()
        return True

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, "streams": self.streams}, indent=1, sort_keys=True))
        os.replace(tmp, self.path)
        try:
            self._mtime = self.path.stat().st_mtime
        except OSError:
            pass

    def resolve(self, query: str) -> str | None:
        """Key for a user-typed name: the key itself, 'system', an app slug or a unique name part."""
        q = query.strip().lower()
        if q in ("system", "system-sounds", "systemsounds"):
            return SYSTEM_KEY
        for k in self.streams:
            if q in (k.lower(), k.lower().split(":", 1)[-1]):
                return k
        hits = [k for k, e in self.streams.items()
                if q in (e.get("name") or "").lower() or q in k.lower()]
        return hits[0] if len(hits) == 1 else None


def same(a: tuple | None, b: tuple | None) -> bool:
    return a is not None and b is not None and a[0] == b[0] and abs(a[1] - b[1]) <= 1


@dataclass
class _Track:
    last_host: tuple | None = None
    last_win: dict = field(default_factory=dict)     # pid -> (muted, volume)


class AudioSync:
    """Decides, per stream, which mute/volume is wanted and which side must be changed.

    A change on the host stream (the user in KDE) wins, then a change of a known
    Windows session (somebody used the Windows mixer); with neither, the stored
    state is enforced, also on sessions that are new.  A stream nobody has a stored
    state for adopts the host stream's state as created (the sound server may have
    restored it).
    """

    def __init__(self, store: AudioStore):
        self.store = store
        self.tracks: dict[str, _Track] = {}

    def forget(self, key: str):
        self.tracks.pop(key, None)

    def step(self, key: str, host: tuple | None, wins: dict, name: str = "") -> tuple:
        """wins: pid -> (muted, volume).  -> (wanted, push_host, [pids to change])."""
        t = self.tracks.setdefault(key, _Track())
        want = self.store.get(key)
        if want is None:
            want = host or (bool(wins) and all(m for m, _ in wins.values()),
                            max((v for _, v in wins.values()), default=100))
        elif host is not None and t.last_host is not None and not same(host, t.last_host) \
                and not same(host, want):
            want = host
        else:
            for pid, st in wins.items():
                old = t.last_win.get(pid)
                if old is not None and not same(st, old) and not same(st, want):
                    want = st
                    break
        t.last_host, t.last_win = host, dict(wins)
        self.store.set(key, want, name)
        return (want, host is not None and not same(host, want),
                [pid for pid, st in wins.items() if not same(st, want)])


# ----------------------------------------------------------------------------
# the sound server
# ----------------------------------------------------------------------------
class _SampleSpec(ctypes.Structure):
    _fields_ = [("format", ctypes.c_int), ("rate", ctypes.c_uint32), ("channels", ctypes.c_uint8)]


class _BufferAttr(ctypes.Structure):
    _fields_ = [("maxlength", ctypes.c_uint32), ("tlength", ctypes.c_uint32),
                ("prebuf", ctypes.c_uint32), ("minreq", ctypes.c_uint32),
                ("fragsize", ctypes.c_uint32)]


_PA_SAMPLE_S16LE = 3
_RATE = 48000
_CTX_READY, _CTX_FAILED = 4, 5
_STREAM_READY, _STREAM_FAILED = 2, 3
_START_CORKED = 0x0001
_pa = None


def _libpulse():
    global _pa
    if _pa is not None:
        return _pa
    lib = ctypes.CDLL(ctypes.util.find_library("pulse") or "libpulse.so.0")
    P, I, S = ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p
    sigs = {
        "pa_threaded_mainloop_new": (P, []), "pa_threaded_mainloop_start": (I, [P]),
        "pa_threaded_mainloop_stop": (None, [P]), "pa_threaded_mainloop_free": (None, [P]),
        "pa_threaded_mainloop_lock": (None, [P]), "pa_threaded_mainloop_unlock": (None, [P]),
        "pa_threaded_mainloop_get_api": (P, [P]),
        "pa_proplist_new": (P, []), "pa_proplist_sets": (I, [P, S, S]), "pa_proplist_free": (None, [P]),
        "pa_context_new_with_proplist": (P, [P, S, P]), "pa_context_connect": (I, [P, S, I, P]),
        "pa_context_get_state": (I, [P]), "pa_context_disconnect": (None, [P]),
        "pa_context_unref": (None, [P]),
        "pa_stream_new_with_proplist": (P, [P, S, ctypes.POINTER(_SampleSpec), P, P]),
        "pa_stream_connect_playback": (I, [P, S, ctypes.POINTER(_BufferAttr), I, P, P]),
        "pa_stream_get_state": (I, [P]), "pa_stream_get_index": (ctypes.c_uint32, [P]),
        "pa_stream_cork": (P, [P, I, P, P]), "pa_operation_unref": (None, [P]),
        "pa_stream_writable_size": (ctypes.c_size_t, [P]),
        "pa_stream_write": (I, [P, P, ctypes.c_size_t, P, ctypes.c_int64, I]),
        "pa_stream_disconnect": (I, [P]), "pa_stream_unref": (None, [P]),
    }
    for name, (res, args) in sigs.items():
        f = getattr(lib, name)
        f.restype, f.argtypes = res, args
    _pa = lib
    return lib


@dataclass
class _Stream:
    ctx: int
    stream: int
    index: int
    corked: bool = True


class PulseStreams:
    """Silent playback streams, one sound-server client each (the client name is what the
    volume applet shows), plus mute/volume access to them through `pactl`."""

    def __init__(self):
        self.pa = _libpulse()
        self.loop = self.pa.pa_threaded_mainloop_new()
        if not self.loop or self.pa.pa_threaded_mainloop_start(self.loop) < 0:
            raise OSError("cannot start a PulseAudio main loop")
        self.api = self.pa.pa_threaded_mainloop_get_api(self.loop)
        self.streams: dict[str, _Stream] = {}
        self._silence = bytes(_RATE * 2)            # 1 s
        self._watch: subprocess.Popen | None = None

    @staticmethod
    def available() -> bool:
        return bool(shutil.which("pactl")) and bool(ctypes.util.find_library("pulse"))

    # -- libpulse --------------------------------------------------------------
    def _locked(self, fn, *args):
        self.pa.pa_threaded_mainloop_lock(self.loop)
        try:
            return fn(*args)
        finally:
            self.pa.pa_threaded_mainloop_unlock(self.loop)

    def _wait(self, getter, obj, ready: int, failed: int, timeout: float = 3.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            st = self._locked(getter, obj)
            if st == ready:
                return True
            if st >= failed:
                return False
            time.sleep(0.02)
        return False

    def _proplist(self, key: str, name: str, app_id: str, icon: str):
        pl = self.pa.pa_proplist_new()
        props = {"application.name": name, "application.icon_name": icon or "computer",
                 "media.role": "winlink-control", "winlink.key": key}
        if app_id:
            props["pipewire.access.portal.app_id"] = app_id
        for k, v in props.items():
            self.pa.pa_proplist_sets(pl, k.encode(), v.encode("utf-8", "replace"))
        return pl

    def ensure(self, key: str, name: str, app_id: str = "", icon: str = "") -> bool:
        """Create the (corked) stream for `key` unless it exists.  False if that failed."""
        if key in self.streams:
            return True
        pa = self.pa
        pl = self._proplist(key, name, app_id, icon)
        ctx = stream = None
        try:
            ctx = self._locked(pa.pa_context_new_with_proplist, self.api, name.encode("utf-8", "replace"), pl)
            if not ctx or self._locked(pa.pa_context_connect, ctx, None, 1, None) < 0 \
                    or not self._wait(pa.pa_context_get_state, ctx, _CTX_READY, _CTX_FAILED):
                raise OSError("no connection to the sound server")
            spec = _SampleSpec(_PA_SAMPLE_S16LE, _RATE, 1)
            attr = _BufferAttr(0xFFFFFFFF, _RATE * 2 * 2, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF)
            stream = self._locked(pa.pa_stream_new_with_proplist, ctx, b"Windows", ctypes.byref(spec), None, pl)
            if not stream or self._locked(pa.pa_stream_connect_playback, stream, None, ctypes.byref(attr),
                                          _START_CORKED, None, None) < 0 \
                    or not self._wait(pa.pa_stream_get_state, stream, _STREAM_READY, _STREAM_FAILED):
                raise OSError("could not create a playback stream")
            self.streams[key] = _Stream(ctx, stream, self._locked(pa.pa_stream_get_index, stream))
            return True
        except OSError as e:
            log.warning("audio: no control stream for %s: %s", name, e)
            self._drop(ctx, stream)
            return False
        finally:
            pa.pa_proplist_free(pl)

    def _drop(self, ctx, stream):
        pa = self.pa
        pa.pa_threaded_mainloop_lock(self.loop)
        try:
            if stream:
                pa.pa_stream_disconnect(stream)
                pa.pa_stream_unref(stream)
            if ctx:
                pa.pa_context_disconnect(ctx)
                pa.pa_context_unref(ctx)
        finally:
            pa.pa_threaded_mainloop_unlock(self.loop)

    def remove(self, key: str):
        s = self.streams.pop(key, None)
        if s:
            self._drop(s.ctx, s.stream)

    def set_corked(self, key: str, corked: bool):
        s = self.streams.get(key)
        if not s or s.corked == corked:
            return
        op = self._locked(self.pa.pa_stream_cork, s.stream, int(corked), None, None)
        if op:
            self._locked(self.pa.pa_operation_unref, op)
        s.corked = corked

    def feed(self):
        """Keep the playing streams supplied with silence."""
        pa = self.pa
        for key, s in list(self.streams.items()):
            if self._locked(pa.pa_stream_get_state, s.stream) != _STREAM_READY:
                log.warning("audio: control stream %s was closed by the sound server", key)
                self.remove(key)
                continue
            if s.corked:
                continue
            n = self._locked(pa.pa_stream_writable_size, s.stream)
            if 0 < n <= 1 << 22:
                n -= n % 2
                buf = self._silence if n <= len(self._silence) else bytes(n)
                self._locked(pa.pa_stream_write, s.stream, buf, min(n, len(buf)), None, 0, 0)

    # -- pactl -----------------------------------------------------------------
    def states(self) -> dict[str, tuple[bool, int]]:
        """key -> (muted, volume percent) of our streams as the sound server has them."""
        try:
            out = subprocess.run(["pactl", "-f", "json", "list", "sink-inputs"], capture_output=True,
                                 text=True, timeout=5).stdout
            items = json.loads(out or "[]")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return {}
        by_index = {s.index: k for k, s in self.streams.items()}
        res = {}
        for it in items:
            key = by_index.get(it.get("index"))
            if key is None or (it.get("properties") or {}).get("winlink.key") != key:
                continue
            vols = []
            for ch in (it.get("volume") or {}).values():
                try:
                    vols.append(int(str(ch.get("value_percent", "100%")).rstrip("%")))
                except (ValueError, AttributeError):
                    pass
            res[key] = (bool(it.get("mute")), max(vols) if vols else 100)
        return res

    def set_state(self, key: str, state: tuple[bool, int]):
        s = self.streams.get(key)
        if not s:
            return
        for args in (["set-sink-input-mute", str(s.index), "1" if state[0] else "0"],
                     ["set-sink-input-volume", str(s.index), f"{int(state[1])}%"]):
            try:
                subprocess.run(["pactl"] + args, capture_output=True, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def watch(self, on_change):
        """Call on_change() whenever a playback stream changes (somebody moved a slider)."""
        def run():
            try:
                self._watch = subprocess.Popen(["pactl", "subscribe"], stdout=subprocess.PIPE,
                                               stderr=subprocess.DEVNULL, text=True,
                                               env={**os.environ, "LC_ALL": "C"})
                for line in self._watch.stdout:
                    if "'change' on sink-input" in line:
                        on_change()
            except OSError:
                pass
        threading.Thread(target=run, name="pactl-subscribe", daemon=True).start()

    def close(self):
        for key in list(self.streams):
            self.remove(key)
        if self._watch and self._watch.poll() is None:
            self._watch.terminate()
        if self.loop:
            self.pa.pa_threaded_mainloop_stop(self.loop)
            self.pa.pa_threaded_mainloop_free(self.loop)
            self.loop = None


# ----------------------------------------------------------------------------
# the bridge
# ----------------------------------------------------------------------------
class AudioBridge:
    """One `step()` per second: Windows sessions <-> control streams."""

    def __init__(self, agent, store: AudioStore, streams_factory=PulseStreams, index_for=None):
        self.agent = agent
        self.store = store
        self.sync = AudioSync(store)
        self._factory = streams_factory
        self.index_for = index_for or (lambda: (None, {}))   # -> (AppIndex, apps dict)
        self.streams = None
        self.groups: dict[str, Group] = {}
        self.on_change = lambda: None

    def step(self):
        if self.streams is None:
            self.streams = self._factory()
            if hasattr(self.streams, "watch"):
                self.streams.watch(self.on_change)
        self.store.reload()
        index, apps = self.index_for()
        self.groups = groups = group_sessions(self.agent.audio_sessions(), index, apps)
        st = self.streams
        for key in [k for k in st.streams if k not in groups]:
            st.remove(key)
            self.sync.forget(key)
        for key, g in groups.items():
            if st.ensure(key, g.name, g.app_id, g.icon):
                st.set_corked(key, not g.active)
        st.feed()
        host = st.states()
        for key, g in groups.items():
            want, push_host, pids = self.sync.step(key, host.get(key), g.states, g.name)
            if push_host:
                log.info("audio: %s -> %s %d%% (host stream)", g.name, "muted" if want[0] else "on", want[1])
                st.set_state(key, want)
            if pids:
                log.info("audio: %s -> %s %d%% (Windows)", g.name, "muted" if want[0] else "on", want[1])
                for pid in pids:
                    self.agent.audio_set(pid, want[0], want[1])

    def reset(self):
        """The session is gone: remove every control stream."""
        if self.streams is not None:
            try:
                self.streams.close()
            except Exception:  # noqa: BLE001 - best effort
                log.exception("audio: closing the control streams failed")
            self.streams = None
        self.groups = {}
        self.sync.tracks.clear()
