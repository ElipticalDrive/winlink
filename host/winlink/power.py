"""Host sleep hook: run a callback just before the host suspends and just after it wakes.

logind announces a sleep with the `PrepareForSleep(true)` signal and the wake-up with
`PrepareForSleep(false)`.  A *delay* inhibitor lock makes logind wait (up to its
InhibitDelayMaxSec, 5 s by default) until the "before" callback is done.

No Python D-Bus binding is needed, only two tools every systemd desktop has:
  * `gdbus monitor` (glib2) prints the signal, one line per signal;
  * `systemd-inhibit ... cat` holds the lock for as long as its stdin is open, so the lock
    is released by closing a pipe, and also when this process dies.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading

log = logging.getLogger("winlink.power")

MONITOR_CMD = ["gdbus", "monitor", "--system", "--dest", "org.freedesktop.login1",
               "--object-path", "/org/freedesktop/login1"]
INHIBIT_CMD = ["systemd-inhibit", "--what=sleep", "--mode=delay", "--who=winlink",
               "--why=Pause the Windows VM", "cat"]


def parse_signal(line: str) -> bool | None:
    """True = going to sleep, False = woke up, None = any other line of `gdbus monitor`."""
    if "org.freedesktop.login1.Manager.PrepareForSleep" not in line:
        return None
    arg = line.rsplit("(", 1)[-1]
    if arg.startswith("true"):
        return True
    if arg.startswith("false"):
        return False
    return None


class SleepWatcher:
    """Calls before_sleep() / after_wake() around host suspend and hibernate (own thread)."""

    RESTART_DELAY = 10.0

    def __init__(self, before_sleep, after_wake, monitor_cmd=None, inhibit_cmd=None):
        self.before_sleep, self.after_wake = before_sleep, after_wake
        self.monitor_cmd = list(monitor_cmd or MONITOR_CMD)
        self.inhibit_cmd = list(INHIBIT_CMD if inhibit_cmd is None else inhibit_cmd)
        self._monitor: subprocess.Popen | None = None
        self._inhibitor: subprocess.Popen | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def available() -> bool:
        return bool(shutil.which(MONITOR_CMD[0]) and shutil.which(INHIBIT_CMD[0]))

    def start(self) -> "SleepWatcher":
        self._thread = threading.Thread(target=self._run, name="sleep-watch", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._release()
        m = self._monitor
        if m and m.poll() is None:
            m.terminate()
        if self._thread:
            self._thread.join(3)

    # -- inhibitor lock ---------------------------------------------------------------
    def _acquire(self) -> None:
        if not self.inhibit_cmd or (self._inhibitor and self._inhibitor.poll() is None):
            return
        try:
            self._inhibitor = subprocess.Popen(self.inhibit_cmd, stdin=subprocess.PIPE,
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            log.warning("no sleep delay lock (%s): the VM may be frozen before it is paused", e)
            self._inhibitor = None

    def _release(self) -> None:
        p, self._inhibitor = self._inhibitor, None
        if not p:
            return
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(2)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()

    # -- signal loop ------------------------------------------------------------------
    def _handle(self, sleeping: bool) -> None:
        if sleeping:
            try:
                self.before_sleep()
            except Exception:  # noqa: BLE001 - never hold up the host's sleep
                log.exception("before-sleep hook failed")
            finally:
                self._release()
        else:
            try:
                self.after_wake()
            except Exception:  # noqa: BLE001
                log.exception("after-wake hook failed")
            finally:
                self._acquire()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._monitor = subprocess.Popen(self.monitor_cmd, stdin=subprocess.DEVNULL,
                                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                                 text=True, errors="replace")
            except OSError as e:
                log.warning("host sleep hook disabled: cannot run %s (%s)", self.monitor_cmd[0], e)
                return
            self._acquire()
            for line in self._monitor.stdout:
                sig = parse_signal(line)
                if sig is not None and not self._stop.is_set():
                    self._handle(sig)
            self._monitor.stdout.close()
            self._monitor.wait()
            self._release()
            if not self._stop.is_set():
                log.warning("sleep monitor exited (code %s); restarting in %.0fs",
                            self._monitor.returncode, self.RESTART_DELAY)
                self._stop.wait(self.RESTART_DELAY)
