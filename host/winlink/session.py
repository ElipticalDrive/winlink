"""winlink session daemon: VM + one FreeRDP RemoteApp session + window link loop.

One background process per user (lock: RUNTIME_DIR/daemon.lock) owns
  * the VM lifecycle on demand (winlink.vm),
  * a single `xfreerdp` RemoteApp (RAIL) connection whose initial program is
    the guest agent, so every Windows top-level window becomes an X11 window,
  * the reconcile loop (winlink.linker) that keeps both sides consistent,
  * the idle policy (end the session / stop the VM when nothing is open),
  * per-app volume control (winlink.audio) and toast notifications (winlink.notify),
  * the host sleep hook (winlink.power): the VM is paused before the host suspends
    and continued after it wakes, then the guest clock is set from the host's.

Control: unix socket RUNTIME_DIR/control.sock, one JSON request line per
connection, one JSON reply line.  Commands: status, ensure, launch, windows,
stop-session, suspend, resume, shutdown.  Log: STATE_DIR/daemon.log
(FreeRDP output: STATE_DIR/xfreerdp.log).  Secrets are passed to xfreerdp via
/args-from:fd:N and never appear in argv or logs.
"""

from __future__ import annotations

import errno
import fcntl
import json
import logging
import logging.handlers
import os
import shlex
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import linker
from .agentclient import AgentClient, AgentError, AgentUnavailable

AGENT_EXE = r"C:\ProgramData\winlink\winlink-agent.exe"
log = logging.getLogger("winlink.daemon")
logging.getLogger("winlink").addHandler(logging.NullHandler())


# ----------------------------------------------------------------------------
# config helpers
# ----------------------------------------------------------------------------
def opt(cfg, name: str, default):
    """Config value with fallback: dataclass field, then unknown TOML keys (_extra)."""
    if hasattr(cfg, name):
        v = getattr(cfg, name)
    else:
        v = getattr(cfg, "_extra", {}).get(name, default)
    if isinstance(default, bool) and isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(default, (int, float)) and not isinstance(default, bool) and isinstance(v, str):
        try:
            return type(default)(v)
        except ValueError:
            return default
    return v


def paths():
    from . import config
    return config.STATE_DIR, config.RUNTIME_DIR


def control_socket_path() -> Path:
    return paths()[1] / "control.sock"


def desktop_marker() -> Path:
    return paths()[1] / "desktop.pid"


def desktop_active() -> bool:
    """True while `winlink desktop` holds the user session with a full desktop."""
    try:
        pid = int(desktop_marker().read_text().strip())
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def winlink_executable() -> str:
    """Absolute path of the `winlink` entry script (what .desktop files call)."""
    from . import config
    return str(Path(config.REPO_DIR) / "winlink")


# ----------------------------------------------------------------------------
# xfreerdp command line
# ----------------------------------------------------------------------------
def scale_options(pct: int) -> list[str]:
    """Calibration point: Windows DPI for RemoteApp windows.

    XWayland in KDE's "apply scaling themselves" mode hands X11 clients physical
    pixels and announces Xft.dpi = 96*scale, so the guest should render at the
    same percentage (/scale-desktop).  /scale (device scale for UWP) only
    accepts 100/140/180, pick the nearest.
    """
    pct = max(100, min(500, int(pct)))
    dev = min((100, 140, 180), key=lambda d: abs(d - pct))
    return [f"/scale-desktop:{pct}", f"/scale:{dev}"]


def resolve_scale(cfg) -> int:
    v = str(opt(cfg, "scale", "auto")).strip().lower()
    if v in ("", "auto", "0"):
        from .x11 import display_scale_percent
        return display_scale_percent()
    try:
        f = float(v.rstrip("%"))
        return int(f * 100) if f < 10 else int(f)
    except ValueError:
        return 100


def build_rdp_args(cfg, mode: str = "rail", scale_pct: int = 100, home: str | None = None,
                   screen: tuple[int, int] | None = None) -> list[str]:
    """Full xfreerdp argument list (one per line for /args-from). Contains the password."""
    home = home or str(Path.home())
    a = [f"/v:127.0.0.1:{cfg.rdp_port}", f"/u:{cfg.username}", f"/p:{cfg.password}"]
    # Loopback to our own VM through QEMU's hostfwd: nothing to MITM short of local
    # root, and the guest's self-signed cert changes on every reinstall, which
    # would make TOFU fail unattended.  Override with rdp_cert = "tofu".
    a.append(f"/cert:{opt(cfg, 'rdp_cert', 'ignore')}")
    a += ["+clipboard", f"/drive:home,{home}"]
    if opt(cfg, "rdp_sound", True):
        a.append("/sound")           # Windows playback -> the host's default output
    if opt(cfg, "rdp_microphone", False):
        a.append("/microphone")      # the host's default input -> Windows recording device
    if opt(cfg, "rdp_share_root", False):
        a.append("/drive:root,/")
    if opt(cfg, "rdp_gfx", True):
        a.append("/gfx")
        if opt(cfg, "rdp_sync_channels", True):
            # Handle the graphics channel on the client's main thread.  On its own thread it
            # deadlocks against RemoteApp window updates (FreeRDP 3.32: restoring a minimized
            # window takes the X display lock, then the graphics lock; a frame arriving on the
            # channel thread takes them the other way round) and the client freezes for good.
            a.append("/tune:FreeRDP_SynchronousDynamicChannels:true")
    a += scale_options(scale_pct)
    kbd = str(opt(cfg, "rdp_kbd", "")).strip()
    if kbd:
        a.append(f"/kbd:{kbd}")
    a.append(f"/log-level:{opt(cfg, 'rdp_log_level', 'WARN')}")
    # No active pointer grab (FreeRDP confines the pointer to its desktop window on every
    # click): a client that stops responding must not keep the pointer from other windows.
    a.append("-grab-mouse")
    if mode == "rail":
        # No /wm-class: it would replace the per-window "RAIL:<hwnd>" class we link by.
        # -grab-keyboard: keep Linux shortcuts (Alt+Tab, Meta) working on the host.
        a += [f"/app:program:{AGENT_EXE},name:winlink,hidef:{'on' if opt(cfg, 'rdp_hidef', True) else 'off'}",
              "-grab-keyboard", "+auto-reconnect"]
    elif mode == "desktop":
        a += ["/t:Windows (winlink)", "+dynamic-resolution", "+auto-reconnect"]
        if screen:
            a.append(f"/size:{int(screen[0] * 0.85)}x{int(screen[1] * 0.85)}")
    else:
        raise ValueError(mode)
    extra = str(opt(cfg, "rdp_extra_args", "")).strip()
    if extra:
        a += shlex.split(extra)
    return a


def redact(args: list[str]) -> list[str]:
    return ["/p:***" if x.startswith("/p:") else x for x in args]


SHIM_SOURCE = Path(__file__).resolve().parent.parent / "shim" / "railpos.c"


def position_shim(state_dir: Path | None = None, source: Path = SHIM_SOURCE) -> str | None:
    """Path of the built railpos.so (see host/shim/railpos.c), compiling it when needed.

    None when it cannot be built (no C compiler or Xlib headers): the session then runs
    without it, and classic dialogs may come up blank where the window manager moves them.
    """
    out = (state_dir or paths()[0]) / "railpos.so"
    try:
        if out.exists() and out.stat().st_mtime >= source.stat().st_mtime:
            return str(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(f".{os.getpid()}.tmp")
        r = subprocess.run([os.environ.get("CC", "cc"), "-shared", "-fPIC", "-O2", "-o", str(tmp),
                            str(source), "-ldl"], capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            tmp.unlink(missing_ok=True)
            log.warning("cannot build %s (dialogs may show blank): %s", source.name,
                        (r.stderr.strip().splitlines() or ["compiler failed"])[-1])
            return None
        os.replace(tmp, out)
        return str(out)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("cannot build %s (dialogs may show blank): %s", source.name, e)
        return None


SHIM_KEEP_MIN_SIZE = "WINLINK_RAILPOS_KEEP_MINSIZE"


def keep_min_size(cfg, binary: str, state_dir: Path | None = None) -> bool:
    """Whether railpos.so leaves the minimum window size in xfreerdp's size hints.

    rdp_keep_min_size: "auto" = only for the patched build of `winlink build-freerdp`,
    whose size hints are right (stock xfreerdp's make small dialogs creep, so the shim
    drops them); true/false for an rdp_binary winlink cannot tell apart.
    """
    v = opt(cfg, "rdp_keep_min_size", "auto")
    if isinstance(v, bool):
        return v
    v = str(v).strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    return is_built_rdp_binary(binary, state_dir)


def rdp_environment(cfg, shim: str | None = None, keep_min_size: bool = False) -> dict | None:
    """Environment for xfreerdp, or None for ours unchanged.

    shim: railpos.so to preload, so that new windows keep the position Windows gave them.
    keep_min_size: tell the shim not to drop the minimum window size (see keep_min_size());
    without a shim there is nothing to tell. A value inherited from our own environment
    does not reach a shim that should drop it.

    With per-app volume control, FreeRDP's own stream (all Windows sound, mixed) gets a
    name that says so and an app id that matches no window: Plasma's task manager would
    otherwise put it on every Windows window, because they all belong to this process.
    """
    env = {}
    if shim:
        env["LD_PRELOAD"] = " ".join(x for x in (shim, os.environ.get("LD_PRELOAD", "")) if x)
    if opt(cfg, "rdp_sound", True) and opt(cfg, "audio_per_app", True):
        from .audio import MASTER_APP_ID
        env["PULSE_PROP_OVERRIDE"] = (
            f'application.name="Windows (all sound)" pipewire.access.portal.app_id={MASTER_APP_ID}')
    if not env:
        return None
    env = {**os.environ, **env}
    if shim:
        if keep_min_size:
            env[SHIM_KEEP_MIN_SIZE] = "1"
        else:
            env.pop(SHIM_KEEP_MIN_SIZE, None)
    return env


def built_rdp_binary(state_dir: Path | None = None) -> Path:
    """Where `winlink build-freerdp` (host/freerdp/build.sh) installs the patched xfreerdp."""
    return (state_dir or paths()[0]) / "freerdp" / "bin" / "xfreerdp"


def resolve_rdp_binary(cfg, state_dir: Path | None = None) -> str:
    """The xfreerdp to run: rdp_binary from the config when set, else the patched build
    if there is one, else xfreerdp from PATH.

    Called for every start, so a build that finishes while the daemon runs is used from
    the next connect on."""
    explicit = str(opt(cfg, "rdp_binary", "") or "").strip()
    if explicit:
        return os.path.expanduser(explicit)
    built = built_rdp_binary(state_dir)
    if built.is_file() and os.access(built, os.X_OK):
        return str(built)
    return "xfreerdp"


def is_built_rdp_binary(binary: str, state_dir: Path | None = None) -> bool:
    return binary == str(built_rdp_binary(state_dir))


def spawn_xfreerdp(args: list[str], log_fh=None, binary: str = "xfreerdp", env=None) -> subprocess.Popen:
    """Start xfreerdp with arguments fed through a pipe (/args-from:fd:N)."""
    r, w = os.pipe()
    data = ("\n".join(args) + "\n").encode()
    if len(data) > 60000:
        raise ValueError("argument list too large for the pipe")
    os.write(w, data)
    os.close(w)
    try:
        return subprocess.Popen([binary, f"/args-from:fd:{r}"], pass_fds=(r,), env=env,
                                stdin=subprocess.DEVNULL,
                                stdout=log_fh if log_fh is not None else subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
    finally:
        os.close(r)


# FreeRDP log text -> failure class.  fatal classes are reported, not retried.
_PATTERNS = [
    ("args", ("Unexpected keyword", "Failed at index", "CommandLineParseArguments")),
    ("auth", ("ERRCONNECT_LOGON_FAILURE", "ERRCONNECT_AUTHENTICATION_FAILED", "STATUS_LOGON_FAILURE",
              "ERRCONNECT_ACCOUNT_LOCKED_OUT", "ERRCONNECT_PASSWORD_EXPIRED", "ERRCONNECT_ACCOUNT_DISABLED",
              "ERRCONNECT_ACCOUNT_RESTRICTION", "STATUS_ACCOUNT_RESTRICTION",
              "ERRCONNECT_INSUFFICIENT_PRIVILEGES", "ERRINFO_SERVER_INSUFFICIENT_PRIVILEGES",
              "ERRCONNECT_PASSWORD_MUST_CHANGE", "ERRCONNECT_LOGON_TYPE_NOT_GRANTED")),
    ("cert", ("certificate verification failure", "ERRCONNECT_TLS_CONNECT_FAILED",
              "The host key for", "CERTIFICATE NAME MISMATCH", "certificate does not match")),
    ("rail", ("RAIL exec error", "RAIL_EXEC_E_")),
    ("replaced", ("ERRINFO_DISCONNECTED_BY_OTHERCONNECTION", "ERRINFO_CONNECTION_REPLACED")),
    ("logoff", ("ERRINFO_LOGOFF_BY_USER", "ERRINFO_RPC_INITIATED_LOGOFF",
                "ERRINFO_RPC_INITIATED_DISCONNECT_BYUSER", "ERRINFO_RPC_INITIATED_DISCONNECT")),
    ("transport", ("ERRCONNECT_CONNECT_FAILED", "ERRCONNECT_CONNECT_TRANSPORT_FAILED",
                   "Connection refused", "ERRCONNECT_CONNECT_CANCELLED", "ERRCONNECT_DNS_NAME_NOT_FOUND",
                   "transport_connect_layer")),
]
FATAL = {"args", "auth", "cert", "rail"}


def classify_exit(code: int | None, lines: list[str]) -> tuple[str, str]:
    """(kind, human message) for an exited xfreerdp, from its exit code and log tail."""
    text = "\n".join(lines)
    for kind, pats in _PATTERNS:
        for p in pats:
            if p in text:
                hit = next((ln for ln in reversed(lines) if p in ln), p)
                msg = hit.split(" - ", 1)[-1].strip()[:300]
                hint = {
                    "auth": "RDP login rejected - check username/password in the winlink config "
                            "and that the account may log on via RDP",
                    "cert": "TLS/certificate problem (rdp_cert option; ~/.config/freerdp/server)",
                    "rail": "RemoteApp launch of the agent failed (allow-list disabled? agent installed?)",
                    "args": "xfreerdp rejected an argument (rdp_extra_args?)",
                }.get(kind, "")
                return kind, f"{hint}: {msg}" if hint else msg
    if code == 0:
        return "ok", "xfreerdp exited normally"
    return "unknown", f"xfreerdp exited with code {code}"


# ----------------------------------------------------------------------------
# control client (used by the CLI)
# ----------------------------------------------------------------------------
class DaemonUnavailable(ConnectionError):
    pass


def request(req: dict, timeout: float = 10.0) -> dict:
    path = control_socket_path()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(path))
        s.sendall((json.dumps(req) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(1 << 20)
            if not chunk:
                break
            buf += chunk
    except (FileNotFoundError, ConnectionRefusedError) as e:
        raise DaemonUnavailable(f"winlink daemon not running ({e.strerror})") from None
    except socket.timeout:
        raise DaemonUnavailable("winlink daemon did not answer in time") from None
    finally:
        s.close()
    if not buf:
        raise DaemonUnavailable("winlink daemon closed the connection")
    return json.loads(buf)


def stop_daemon(wait: float = 20.0) -> bool:
    """Ask the daemon to exit and wait until it is gone. False if it was not running."""
    try:
        request({"cmd": "shutdown"})
    except DaemonUnavailable:
        return False
    end = time.monotonic() + wait
    while time.monotonic() < end and control_socket_path().exists():
        time.sleep(0.1)
    return True


def daemon_running() -> bool:
    try:
        return bool(request({"cmd": "status"}, timeout=3).get("ok"))
    except (DaemonUnavailable, OSError, ValueError):
        return False


def spawn_daemon(wait: float = 15.0) -> bool:
    """Start the daemon detached (if not already running) and wait for its socket."""
    if daemon_running():
        return True
    state_dir, _ = paths()
    state_dir.mkdir(parents=True, exist_ok=True)
    errlog = open(state_dir / "daemon.stderr.log", "ab")
    subprocess.Popen([sys.executable, winlink_executable(), "daemon", "--foreground"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errlog,
                     start_new_session=True, close_fds=True)
    errlog.close()
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if daemon_running():
            return True
        time.sleep(0.2)
    return False


def ensure_session(timeout: float = 400.0, progress=None) -> dict:
    """Ask the daemon for a running RemoteApp session and wait until it's ready."""
    if not spawn_daemon():
        raise DaemonUnavailable("could not start the winlink daemon (see daemon.log)")
    r = request({"cmd": "ensure"})
    if not r.get("ok"):
        raise RuntimeError(r.get("error") or "daemon refused")
    end, last = time.monotonic() + timeout, None
    while True:
        st = request({"cmd": "status"})
        state = st.get("state")
        if state == "running":
            return st
        if state == "error":
            raise RuntimeError(st.get("error") or "session failed")
        if state in ("idle", "desktop") and not st.get("wanted"):
            raise RuntimeError(st.get("error") or f"session not wanted (state {state})")
        if progress and state != last:
            progress(state)
        last = state
        if time.monotonic() > end:
            raise TimeoutError(f"session not ready after {timeout:.0f}s (state: {state})")
        time.sleep(0.5)


# ----------------------------------------------------------------------------
# the daemon
# ----------------------------------------------------------------------------
def setup_logging(state_dir: Path, foreground_console: bool = False):
    state_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger("winlink")
    root.setLevel(logging.DEBUG if os.environ.get("WINLINK_DEBUG") else logging.INFO)
    h = logging.handlers.RotatingFileHandler(state_dir / "daemon.log", maxBytes=2 << 20, backupCount=2)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root.addHandler(h)
    if foreground_console and sys.stderr.isatty():
        c = logging.StreamHandler()
        c.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
        root.addHandler(c)


class Daemon:
    BACKOFF = (2, 5, 10, 30, 60)

    def __init__(self, cfg, vm_module=None, x11_factory=None, rdp_binary: str | None = None):
        self.cfg = cfg
        self.state_dir, self.runtime_dir = paths()
        self._vm = vm_module
        self._x11_factory = x11_factory
        self.rdp_binary = rdp_binary      # None = resolve_rdp_binary(cfg) at every start
        self._rdp_binary_logged: str | None = None
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.stopping = False
        self.state = "idle"          # idle|starting-vm|connecting|waiting-agent|running|stopping|error|desktop
        self.error = ""
        self.wanted = False
        self.mode = "rail"           # rail | desktop (full session owned by the CLI)
        self.vm_autostart = False
        self.proc: subprocess.Popen | None = None
        self.proc_started = 0.0
        self.proc_log: list[str] = []
        self.stop_requested: subprocess.Popen | None = None   # the xfreerdp that _stop_session is ending
        self.hung: subprocess.Popen | None = None             # the xfreerdp that _kill_if_hung killed
        self.backoff_i = 0
        self.next_start = 0.0
        self.agent = AgentClient.from_config(cfg)
        self.agent_info: dict = {}
        self.last_ping = float("-inf")
        self.agent_deadline = 0.0
        self.x11 = None
        self.rec = linker.Reconciler(self._calibration(), self._policy())
        self.snapshot: dict = {}
        self.seen_xids: set[int] = set()
        self.fast_until = 0.0        # poll faster until then: a window just appeared
        self.last_active = time.monotonic()
        self.recent_launches: dict[int, tuple[str, float]] = {}  # pid -> (slug, time)
        self.store = None
        self.index = None
        self._store_mtime = -1.0
        self.scale = 100
        self.sleeping = False        # between logind's "going to sleep" and "woke up"
        self.sleep_watcher = None
        self.clock_busy = False
        self.clock_next = 0.0        # earliest monotonic time of the next guest clock correction
        self.clock_warned = False
        self.hang_watch = None       # rdpwatch.HangWatch of self.proc
        # per-app volume control and toast notifications: their own thread and agent connection
        self.bridge_agent = AgentClient.from_config(cfg)
        self.bridge_wake = threading.Event()
        self.audio = None            # audio.AudioBridge
        self.toasts = None           # notify.ToastBridge
        self.bridge_old_agent = None  # agent version that lacks the commands

    # -- config-derived ------------------------------------------------------------
    def _calibration(self) -> linker.Calibration:
        c = self.cfg
        return linker.Calibration(rect_mode=str(opt(c, "link_rect", "window")),
                                  scale=float(opt(c, "link_scale", 1.0)),
                                  dx=int(opt(c, "link_dx", 0)), dy=int(opt(c, "link_dy", 0)),
                                  tolerance=int(opt(c, "link_tolerance", 4)))

    def _policy(self) -> linker.Policy:
        c = self.cfg
        return linker.Policy(state_mode=str(opt(c, "state_correction", "apply")),
                             geometry_mode=str(opt(c, "geometry_correction", "log")),
                             desktop_file_mode=str(opt(c, "desktop_file_property", "apply")))

    @property
    def vm(self):
        if self._vm is None:
            from . import vm
            self._vm = vm
        return self._vm

    # -- app index ------------------------------------------------------------------
    def _app_index(self):
        from .apps import AppIndex, AppStore
        if self.store is None:
            self.store = AppStore(self.state_dir)
        m = self.store.mtime()
        if m != self._store_mtime:
            self.store = AppStore(self.state_dir)
            self.index = AppIndex(self.store, self.cfg.username)
            self._store_mtime = m
        return self.index

    # -- control ----------------------------------------------------------------------
    def handle(self, req: dict) -> dict:
        cmd = req.get("cmd")
        if self.stopping and cmd != "status":
            return {"ok": False, "error": "daemon is shutting down"}
        with self.lock:
            if cmd == "status":
                return {"ok": True, **self.status()}
            if cmd == "ensure":
                if desktop_active():
                    return {"ok": False, "error": "a full Windows desktop session is open; close it first"}
                if self.mode == "desktop":  # `winlink desktop` ended without sending resume
                    self.mode = "rail"
                if not self.wanted or self.state == "error":
                    self.error, self.backoff_i, self.next_start = "", 0, 0.0
                    if self.state == "error":
                        self.state = "idle"
                self.wanted, self.vm_autostart = True, True
                self.last_active = time.monotonic()
                self.wake.set()
                return {"ok": True, **self.status()}
            if cmd == "windows":
                return {"ok": True, **self.snapshot, "state": self.state}
            if cmd == "resume":
                self.mode = "rail"
                if self.state == "desktop":
                    self.state = "idle"
                return {"ok": True}
            if cmd == "shutdown":
                # Disconnects RDP (Windows apps keep running in the disconnected session).
                self.stopping = True
                self.wake.set()
                return {"ok": True}
        if cmd == "launch":
            return self._launch(req)
        if cmd in ("stop-session", "suspend"):
            r = self._stop_session(force=bool(req.get("force")), logoff=bool(req.get("logoff")))
            if cmd == "suspend" and r.get("ok"):
                with self.lock:
                    self.mode, self.state = "desktop", "desktop"
            return r
        return {"ok": False, "error": f"unknown command {cmd!r}"}

    def status(self) -> dict:
        return {"state": self.state, "error": self.error, "wanted": self.wanted, "mode": self.mode,
                "rdp_pid": self.proc.pid if self.proc and self.proc.poll() is None else None,
                "agent": self.agent_info, "windows": self.snapshot.get("presentable", 0),
                "daemon_pid": os.getpid(), "scale": self.scale}

    def _launch(self, req: dict) -> dict:
        """Launch via the agent on a dedicated connection.

        ShellExecuteEx blocks while e.g. a UAC prompt is open, so the launch runs in its
        own thread/connection and the caller gets an answer after at most a few seconds.
        """
        if self.state != "running":
            return {"ok": False, "error": f"session not ready (state {self.state})"}
        result: dict = {}
        done = threading.Event()
        slug = req.get("app")

        def worker():
            c = AgentClient.from_config(self.cfg, timeout=600)
            try:
                r = c.launch(req.get("target", ""), req.get("args", ""), req.get("cwd", ""))
                pid = int(r.get("pid") or 0)
                if pid and slug:
                    self.recent_launches[pid] = (slug, time.monotonic())
                log.info("launched %s (pid %s)", req.get("target"), pid or "?")
                result.update(r)
            except (AgentError, AgentUnavailable, TimeoutError, ValueError) as e:
                log.warning("launch of %s failed: %s", req.get("target"), e)
                result.update({"ok": False, "error": str(e)})
            finally:
                c.close()
                done.set()
                self.wake.set()

        self.last_active = time.monotonic()
        threading.Thread(target=worker, name="launch", daemon=True).start()
        if done.wait(float(req.get("wait", 8.0))):
            return result
        return {"ok": True, "pending": True,
                "note": "still starting (waiting for a prompt such as UAC?)"}

    def _stop_session(self, force: bool = False, logoff: bool = False) -> dict:
        with self.lock:
            n = self.snapshot.get("presentable", 0)
            if self.state == "running" and n and not force:
                return {"ok": False, "error": f"{n} Windows window(s) still open", "windows": n}
            self.wanted = False
            proc = self.stop_requested = self.proc
            self.state = "stopping" if proc and proc.poll() is None else "idle"
        if proc and proc.poll() is None:
            try:
                # Sign the session out (forced; only reached with no windows open or when the
                # caller confirmed).  Merely quitting the agent leaves the RemoteApp session
                # running (rdpinit keeps it alive), so xfreerdp would never exit.
                self.agent.logoff()
            except Exception as e:  # noqa: BLE001 - best effort
                log.warning("agent quit/logoff failed: %s", e)
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                log.warning("xfreerdp did not exit after quit; terminating")
                proc.terminate()
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        with self.lock:
            self.state = "idle"
            self.agent_info = {}
            self.snapshot = {}
        self.wake.set()
        return {"ok": True}

    # -- control server -------------------------------------------------------------
    def _serve(self):
        daemon = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    line = self.rfile.readline(1 << 20)
                    req = json.loads(line or b"{}")
                    resp = daemon.handle(req if isinstance(req, dict) else {})
                except Exception as e:  # noqa: BLE001 - report to client
                    log.exception("control request failed")
                    resp = {"ok": False, "error": f"internal error: {e}"}
                try:
                    self.wfile.write((json.dumps(resp, default=str) + "\n").encode())
                except OSError:
                    pass

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

        path = control_socket_path()
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        old = os.umask(0o077)
        try:
            self.server = Server(str(path), Handler)
        finally:
            os.umask(old)
        threading.Thread(target=self.server.serve_forever, name="control", daemon=True).start()

    # -- host sleep / guest clock ---------------------------------------------------
    def _before_host_sleep(self):
        """logind is about to suspend the host (it waits for us, a few seconds at most)."""
        self.sleeping = True
        if self.vm.is_running() and self.vm.pause():
            log.info("host is going to sleep: VM paused")

    def _after_host_wake(self):
        try:
            if self.vm.is_running() and self.vm.resume():
                log.info("host woke up: VM resumed")
        finally:
            now = time.monotonic()
            with self.lock:
                self.sleeping = False
                self.last_ping = float("-inf")    # ping at once: its reply carries the guest clock
                self.clock_next = 0.0
                if self.proc is not None:
                    self.agent_deadline = now + float(opt(self.cfg, "agent_timeout", 120))
                if self.hang_watch:
                    self.hang_watch.reset()
            self.wake.set()

    def _check_clock(self, info: dict):
        """A paused or frozen guest's clock stops; set it from the host's when it is off.

        Setting the Windows clock needs SYSTEM, so the correction is a signed job
        (winlink.guest.run_job), started here and finished on its own thread.
        """
        if not opt(self.cfg, "clock_sync", True) or self.clock_busy:
            return
        t = info.get("time")
        if not isinstance(t, (int, float)):
            if not self.clock_warned:
                self.clock_warned = True
                log.warning("agent %s does not report its clock: no clock sync after a host sleep "
                            "(run `winlink agent-update`)", info.get("version", "?"))
            return
        offset = time.time() - t / 1000.0
        if abs(offset) < float(opt(self.cfg, "clock_tolerance", 5.0)) or time.monotonic() < self.clock_next:
            return
        self.clock_busy = True
        threading.Thread(target=self._fix_clock, args=(offset,), name="clock", daemon=True).start()

    def _fix_clock(self, seen: float):
        from . import guest
        ag = AgentClient.from_config(self.cfg, timeout=30)
        try:
            # Measure again on this connection, then adjust by the difference: the result does
            # not depend on how long the job takes to start.
            offset = time.time() - float(ag.ping()["time"]) / 1000.0
            log.info("guest clock is %+.1fs off the host's (first seen %+.1fs): correcting", -offset, -seen)
            guest.run_job(ag, self.cfg, f"Set-Date -Adjust ([TimeSpan]::FromMilliseconds({int(offset * 1000)})) "
                                        f"| Out-Null", timeout=90)
            left = time.time() - float(ag.ping()["time"]) / 1000.0
            log.info("guest clock corrected (now %+.1fs off)", -left)
        except Exception as e:  # noqa: BLE001 - retried by the next ping
            log.warning("guest clock correction failed: %s", e)
        finally:
            ag.close()
            self.clock_next = time.monotonic() + 60
            self.clock_busy = False

    def _sync_cursor(self):
        """Once per agent connection: size the Windows pointer like the host's (winlink.cursor).

        xfreerdp cannot scale the pointer bitmaps, so Windows is asked for them at the size
        the host uses; the guest skips the change when its CursorBaseSize already matches.
        """
        from . import cursor
        try:
            size = cursor.target_base_size(opt(self.cfg, "cursor_size", "auto"), self.scale)
        except Exception as e:  # noqa: BLE001 - cosmetic, never stop the session for it
            log.warning("cursor size: %s", e)
            return
        if size is None:
            return

        def run():
            ag = AgentClient.from_config(self.cfg, timeout=60)
            try:
                r = ag.exec(cursor.apply_command(size), timeout=60)
                out = [l for l in (r.get("output") or "").splitlines() if l.startswith(("set ", "unchanged "))]
                log.info("guest cursor base size: %s", out[0] if out else r)
            except Exception as e:  # noqa: BLE001
                log.warning("guest cursor size %d failed: %s", size, e)
            finally:
                ag.close()
        threading.Thread(target=run, name="cursor", daemon=True).start()

    # -- per-app volume / notifications ---------------------------------------------
    def _bridge_setup(self):
        if self.audio is None and opt(self.cfg, "audio_per_app", True) and opt(self.cfg, "rdp_sound", True):
            from . import audio
            if audio.PulseStreams.available():
                self.audio = audio.AudioBridge(
                    self.bridge_agent, audio.AudioStore(self.state_dir),
                    index_for=lambda: (self._app_index(), self.store.apps))
                self.audio.on_change = self.bridge_wake.set
            else:
                self.audio = False
                log.warning("per-app volume control is off: pactl or libpulse not found")
        if self.toasts is None and opt(self.cfg, "notifications", True):
            from . import notify
            from .x11 import X11
            self.toasts = notify.ToastBridge(self.bridge_agent, notify.BlockStore(self.state_dir),
                                             self._x11_factory or X11, notify.menu_argv())

    def _bridge_loop(self):
        """Mirrors Windows audio sessions and toast banners while the session runs."""
        was_running = False
        while not self.stopping:
            running = (self.state == "running" and not self.sleeping and self.proc is not None
                       and bool(self.agent_info)
                       and self.agent_info.get("version") != self.bridge_old_agent)
            try:
                if running:
                    self._bridge_setup()
                    if self.toasts:
                        self.toasts.step()
                    if self.audio:
                        self.audio.step()
                elif was_running:
                    self._bridge_reset()
            except (AgentUnavailable, TimeoutError, OSError) as e:
                log.debug("bridge: %s", e)
                self.bridge_agent.close()
            except AgentError as e:
                if "unknown command" in str(e):
                    self.bridge_old_agent = self.agent_info.get("version")
                    log.warning("agent %s has no audio/notification commands: per-app volume and "
                                "notification handling are off (run `winlink agent-update`)",
                                self.bridge_old_agent)
                    self._bridge_reset()
                else:
                    log.warning("bridge: %s", e)
            except Exception:  # noqa: BLE001 - never take the daemon down
                log.exception("bridge iteration failed")
                self.bridge_wake.wait(5.0)
            was_running = running
            self.bridge_wake.wait(1.0)
            self.bridge_wake.clear()
        self._bridge_reset()
        if self.toasts:
            self.toasts.close()

    def _bridge_reset(self):
        if self.audio:
            self.audio.reset()
        if self.toasts:
            self.toasts.reset()

    # -- xfreerdp ---------------------------------------------------------------------
    def _start_rdp(self):
        scale = resolve_scale(self.cfg)
        self.scale = scale
        args = build_rdp_args(self.cfg, "rail", scale)
        log.info("starting xfreerdp: %s", " ".join(redact(args)))
        # The new client's X windows reuse the ids of the old client's.
        self.rec.reset()
        if self.x11 is not None and hasattr(self.x11, "forget_classes"):
            self.x11.forget_classes()
        if self.toasts:
            self.toasts.reset()
        shim = position_shim() if opt(self.cfg, "rdp_keep_position", True) else None
        binary = self.rdp_binary or resolve_rdp_binary(self.cfg, self.state_dir)
        if binary != self._rdp_binary_logged:
            self._rdp_binary_logged = binary
            log.info("using xfreerdp: %s%s", binary,
                     " (patched build from `winlink build-freerdp`)"
                     if is_built_rdp_binary(binary, self.state_dir) else "")
        self.proc = spawn_xfreerdp(args, binary=binary,
                                   env=rdp_environment(
                                       self.cfg, shim, keep_min_size(self.cfg, binary, self.state_dir)))
        self.proc_started = time.monotonic()
        self.proc_log = []
        self.agent_deadline = time.monotonic() + float(opt(self.cfg, "agent_timeout", 120))
        from .rdpwatch import HangWatch
        self.hang_watch = HangWatch(self.proc.pid, int(self.cfg.rdp_port),
                                    float(opt(self.cfg, "rdp_hang_seconds", 5) or 0))
        threading.Thread(target=self._pump_rdp_output, args=(self.proc,), daemon=True,
                         name="xfreerdp-log").start()

    def _pump_rdp_output(self, proc):
        path = self.state_dir / "xfreerdp.log"
        try:
            if path.stat().st_size > 5 << 20:  # FreeRDP is chatty: keep one old generation
                os.replace(path, path.with_suffix(".log.1"))
        except OSError:
            pass
        with open(path, "ab") as fh:
            fh.write(f"--- xfreerdp pid {proc.pid} started {time.ctime()}\n".encode())
            for raw in proc.stdout:
                fh.write(raw)
                fh.flush()
                line = raw.decode("utf-8", "replace").rstrip()
                if proc is self.proc:
                    self.proc_log.append(line)
                    del self.proc_log[:-200]
        proc.stdout.close()

    def _kill_if_hung(self) -> bool:
        """Kill an xfreerdp that stopped reading its connection (see rdpwatch).

        A frozen client keeps its windows on screen, ignores close requests and holds
        whatever input it had when it froze; SIGKILL makes the X server drop all of that.
        The Windows session and its apps survive and come back with the next connection.
        """
        w = self.hang_watch
        stalled = w.check() if w else 0.0
        if not stalled:
            return False
        log.error("xfreerdp (pid %d) is hung: %d bytes from the server unread for %.0fs; killing it",
                  self.proc.pid, w.unread, stalled)
        self.hung = self.proc
        self.proc.kill()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            pass
        return True

    def _rdp_exited(self):
        code = self.proc.returncode
        time.sleep(0.2)  # let the log pump drain
        kind, msg = classify_exit(code, self.proc_log)
        ran = time.monotonic() - self.proc_started
        requested = self.proc is self.stop_requested
        hung = self.proc is self.hung
        if hung:
            kind, msg = "hung", "killed after it stopped responding"
        self.proc = self.stop_requested = self.hung = self.hang_watch = None
        self.agent.close()
        self.agent_info = {}
        self.snapshot = {}
        log.info("xfreerdp exited (code %s, %s after %.0fs): %s", code, kind, ran, msg)
        with self.lock:
            if not self.wanted or self.mode == "desktop":
                self.state = "desktop" if self.mode == "desktop" else "idle"
                return
            if requested:
                # Ended by `session stop` and asked for again before this exit was seen: the
                # sign-out below belongs to the old session, so start the new one right away.
                self.state, self.next_start = "connecting", 0.0
                return
            if kind in FATAL:
                self.state, self.error, self.wanted = "error", msg, False
                log.error("session failed: %s", msg)
                return
            if kind == "logoff":
                # Server ended the RemoteApp connection (sign-out, or the last app window
                # closed).  Don't reconnect on our own; the next `winlink run` will.
                self.state, self.wanted = "idle", False
                return
            if kind == "replaced":
                self.state, self.wanted = "idle", False
                self.error = "the Windows session was taken over by another RDP connection"
                return
            if ran > 60:
                self.backoff_i = 0
            delay = self.BACKOFF[min(self.backoff_i, len(self.BACKOFF) - 1)]
            if hung and self.backoff_i == 0:
                delay = 0        # bring the windows back at once; repeated hangs back off
            self.backoff_i += 1
            self.next_start = time.monotonic() + delay
            self.state = "connecting"
            log.info("restarting xfreerdp in %ss", delay)

    # -- main loop --------------------------------------------------------------------
    def tick(self) -> float:
        """One supervisor iteration; returns seconds to sleep."""
        now = time.monotonic()
        if self.sleeping:            # the VM is paused: nothing in it can answer
            return 1.0
        if self.proc is not None and self.proc.poll() is None and self._kill_if_hung():
            return 0.2
        if self.proc is not None and self.proc.poll() is not None:
            self._rdp_exited()
        if not self.wanted:
            if self.state not in ("error", "desktop", "stopping"):
                self.state = "idle"
            return 5.0
        # VM
        if not self.vm.is_running():
            if not self.vm_autostart:
                log.warning("VM is no longer running; dropping the session")
                with self.lock:
                    self.wanted, self.state = False, "idle"
                    self.error = "the VM was stopped"
                return 1.0
            self.state = "starting-vm"
            log.info("starting VM")
            try:
                self.vm.start(wait=True, timeout=int(opt(self.cfg, "vm_start_timeout", 300)))
            except Exception as e:  # noqa: BLE001
                with self.lock:
                    self.state, self.error, self.wanted = "error", f"VM start failed: {e}", False
                log.error("VM start failed: %s", e)
                return 1.0
        self.vm_autostart = False
        if not self.wanted:  # session stopped while we were booting the VM
            return 1.0
        # RDP client
        if self.proc is None:
            if now < self.next_start:
                return min(1.0, self.next_start - now)
            self.state = "connecting"
            if hasattr(self.vm, "wait_rdp") and not self.vm.wait_rdp(timeout=120):
                log.warning("RDP port not answering yet")
                self.next_start = time.monotonic() + 5
                return 1.0
            try:
                self._start_rdp()
            except OSError as e:
                with self.lock:
                    self.state, self.error, self.wanted = "error", f"cannot run xfreerdp: {e}", False
                return 1.0
            self.state = "waiting-agent"
            return 1.0
        # agent
        if not self.agent_info:
            self.state = "waiting-agent"
            try:
                self.agent_info = self.agent.ping()
                self.last_ping = now
                log.info("agent ready: %s", {k: v for k, v in self.agent_info.items() if k != "ok"})
                self.state = "running"
                self.last_active = time.monotonic()
                self._check_clock(self.agent_info)
                self._sync_cursor()
            except (AgentUnavailable, AgentError, TimeoutError, OSError) as e:
                self.agent.close()
                if now > self.agent_deadline:
                    log.error("agent did not answer within the timeout (%s); restarting session", e)
                    self.error = f"agent not reachable: {e}"
                    self.proc.terminate()
                return 1.0
        # reconcile
        try:
            if now - self.last_ping > 60:  # keep status fresh (agent may have self-updated)
                self.agent_info = self.agent.ping()
                self.last_ping = now
                self._check_clock(self.agent_info)
            n = self.reconcile_once()
        except (AgentUnavailable, TimeoutError, OSError) as e:
            log.warning("lost agent: %s", e)
            self.agent.close()
            self.agent_info = {}
            self.agent_deadline = time.monotonic() + 60
            return 1.0
        except AgentError as e:
            log.warning("agent list failed: %s", e)
            return 2.0
        # idle policy
        if n:
            self.last_active = time.monotonic()
        idle_min = float(opt(self.cfg, "idle_minutes", 30) or 0)
        if idle_min > 0 and time.monotonic() - self.last_active > idle_min * 60:
            log.info("no Windows windows for %.0f min: ending the session", idle_min)
            self._stop_session(force=False)
            if opt(self.cfg, "idle_shutdown_vm", False):
                log.info("idle: shutting down the VM")
                try:
                    self.vm.stop()
                except Exception as e:  # noqa: BLE001
                    log.error("VM stop failed: %s", e)
            return 1.0
        if time.monotonic() < self.fast_until:
            return 0.3               # menus, submenus and dialogs tend to follow one another
        return 1.0 if n else 2.0

    def _x(self):
        if self.x11 is None:
            if self._x11_factory:
                self.x11 = self._x11_factory()
            else:
                from .x11 import X11
                self.x11 = X11()
        return self.x11

    def reconcile_once(self) -> int:
        reply = self.agent.list_windows()
        wins = [linker.WinWin.from_dict(d) for d in reply.get("windows") or []]
        x = self._x()
        rdp_pid = self.proc.pid if self.proc else 0
        xws = [xw for xw in x.windows_matching(lambda h: linker.is_rail_window(*h))
               if not xw.pid or not rdp_pid or xw.pid == rdp_pid]
        xs = [linker.XSide.from_xwin(xw) for xw in xws]
        xids = {xw.xid for xw in xws}
        if xids - self.seen_xids:
            self.fast_until = time.monotonic() + 5.0
        self.seen_xids = xids
        if any(w.cls == "Shell_TrayWnd" and w.exe_base == "explorer.exe" for w in wins):
            return self._desktop_session_detected(wins)
        index = self._app_index()
        self._learn(wins, index)
        res = self.rec.step(time.monotonic(), wins, xs, app_for=index.desktop_for,
                            agent_pid=int(self.agent_info.get("pid") or 0),
                            extra_hwnds=(self.toasts.hwnd,) if self.toasts else ())
        for a in res.actions:
            self._apply(a, x)
        sw, sh = x.screen_size()
        self.snapshot = {
            "time": time.time(), "presentable": res.presentable, "foreground": reply.get("foreground"),
            "links": [l.to_dict() for l in res.links], "ghosts": res.ghosts,
            "unlinked_x": res.unlinked_x, "windows_raw": reply.get("windows") or [],
            "x_raw": [xw.to_dict() for xw in xws],
            "calibration": {**self.rec.cal.__dict__, "x_screen": [sw, sh], "workarea": x.workarea(),
                            "scale_desktop": self.scale},
            "policy": {"state": self.rec.policy.state_mode, "geometry": self.rec.policy.geometry_mode},
        }
        return res.presentable

    def _desktop_session_detected(self, wins) -> int:
        """We reattached to a full-desktop session (explorer shell): RAIL can't present it."""
        n = sum(1 for w in wins if linker.presentable(w, int(self.agent_info.get("pid") or 0)))
        if n == 0:
            log.warning("reattached to a full-desktop Windows session; signing it out for a clean "
                        "RemoteApp session")
            self.agent.logoff()  # xfreerdp exits with LOGOFF and is restarted (wanted stays True)
            self.agent_info = {}
            self.agent_deadline = time.monotonic() + 120
        elif not self.error:
            self.error = (f"the Windows session is a full-desktop session with {n} open window(s) "
                          f"that cannot be shown as Linux windows; save your work via `winlink desktop` "
                          f"or run `winlink session stop --force` to sign it out")
            log.error(self.error)
        self.snapshot = {"time": time.time(), "presentable": n, "links": [], "ghosts": [],
                         "unlinked_x": [], "windows_raw": [], "x_raw": []}
        return n

    def _learn(self, wins, index):
        if not self.recent_launches:
            return
        now = time.monotonic()
        for pid, (slug, t) in list(self.recent_launches.items()):
            if now - t > 120:
                del self.recent_launches[pid]
                continue
            for w in wins:
                if w.pid == pid and w.exe and index.slug_for(w.aumid, w.exe) is None:
                    log.info("learned %s -> %s", w.exe, slug)
                    self.store.learn_exe(w.exe, slug)
                    self.store.save()
                    del self.recent_launches[pid]
                    break

    def _apply(self, a: linker.Action, x):
        try:
            if a.kind == "log":
                log.info("link: %s", a)
            elif a.kind == "refresh":
                log.info("link: %s", a)
                self.agent.refresh(a.hwnd)
            elif a.kind == "relayout":
                log.info("link: %s", a)
                self.agent.relayout(a.hwnd)
            elif a.kind == "withdraw":
                log.info("link: %s", a)
                x.withdraw(a.xid)
            elif a.kind == "show":
                log.info("link: %s", a)
                self.agent.show(a.hwnd, a.args[0])
            elif a.kind == "move":
                log.info("link: %s", a)
                self.agent.move(a.hwnd, *a.args)
            elif a.kind == "x_state":
                log.info("link: %s", a)
                target, current = a.args
                if target == "minimized":
                    x.request_iconify(a.xid)
                elif current == "minimized":
                    # FreeRDP race (xf_event PropertyNotify reads a stale WM_STATE=Iconic while
                    # its rail_state is already "restored" and answers SC_MINIMIZE): put Windows
                    # back to minimized first so both agree, then de-iconify the X window; FreeRDP
                    # then sends SC_RESTORE itself and Windows restores to its previous state.
                    self.agent.show(a.hwnd, "minimize")
                    time.sleep(0.4)
                    x.request_activate(a.xid)
                else:
                    x.request_maximize(a.xid, target == "maximized")
            elif a.kind == "x_taskbar":
                log.info("link: %s", a)
                x.set_window_type(a.xid, "_NET_WM_WINDOW_TYPE_NORMAL")
                x.request_state(a.xid, 0, "_NET_WM_STATE_SKIP_TASKBAR", "_NET_WM_STATE_SKIP_PAGER")
            elif a.kind == "x_move":
                log.info("link: %s", a)
                x.request_moveresize(a.xid, *a.args)
            elif a.kind == "x_place":
                log.info("link: %s", a)
                x.move_resize(a.xid, *a.args)
            elif a.kind == "set_desktop_file":
                log.debug("link: %s", a)
                x.set_desktop_file(a.xid, a.args[0])
        except AgentError as e:
            log.warning("link action %s failed: %s", a.kind, e)

    def run(self) -> int:
        self.runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        lockf = open(self.runtime_dir / "daemon.lock", "a+")
        try:
            fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EACCES):
                print("winlink daemon already running", file=sys.stderr)
                return 1
            raise
        lockf.seek(0)
        lockf.truncate()
        lockf.write(f"{os.getpid()}\n")
        lockf.flush()
        self._serve()
        log.info("daemon started (pid %d)", os.getpid())
        if opt(self.cfg, "sleep_pause", True):
            from .power import SleepWatcher
            if SleepWatcher.available():
                self.sleep_watcher = SleepWatcher(self._before_host_sleep, self._after_host_wake).start()
            else:
                log.warning("host sleep hook disabled: gdbus or systemd-inhibit not found")
            try:        # paused by a daemon that died around a host sleep
                if self.vm.is_running() and self.vm.resume():
                    log.info("VM was left paused: resumed")
            except Exception as e:  # noqa: BLE001
                log.warning("could not check the VM state: %s", e)

        self.bridge_thread = threading.Thread(target=self._bridge_loop, name="bridge", daemon=True)
        self.bridge_thread.start()

        def on_signal(signum, _frame):
            self.stopping = True
            self.wake.set()
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
        try:
            while not self.stopping:
                try:
                    delay = self.tick()
                except Exception:  # noqa: BLE001 - keep the daemon alive
                    log.exception("supervisor iteration failed")
                    delay = 5.0
                self.wake.wait(delay)
                self.wake.clear()
        finally:
            log.info("daemon stopping")
            self.bridge_wake.set()
            self.bridge_thread.join(5)
            if self.sleep_watcher:
                self.sleep_watcher.stop()
            if self.proc and self.proc.poll() is None:
                # Disconnect only: the Windows session (and its apps) survives and is
                # re-presented when the next daemon reconnects.
                self.wanted = False
                self.proc.terminate()
                try:
                    self.proc.wait(10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            self.server.shutdown()
            try:
                control_socket_path().unlink()
            except FileNotFoundError:
                pass
            if self.x11:
                self.x11.close()
        return 0


def run_daemon(foreground_console: bool = True) -> int:
    from . import config
    cfg = config.load()
    setup_logging(config.STATE_DIR, foreground_console)
    return Daemon(cfg).run()
