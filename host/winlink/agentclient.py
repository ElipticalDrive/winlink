"""Client for the winlink guest agent (TCP, tab-separated requests, JSON-line replies).

Protocol: request = "<token>\\t<cmd>\\t<arg>...\\n" (UTF-8); response = one JSON
object per line; the connection stays open for further requests.  The agent is
reached through QEMU's host forward on 127.0.0.1:<agent_port>.

`AgentClient` keeps one connection, reconnects transparently once per call if
it was dropped, and is safe to share between threads (calls are serialised).
"""

from __future__ import annotations

import base64
import json
import socket
import threading
import time

DEFAULT_TIMEOUT = 10.0


class AgentError(RuntimeError):
    """The agent answered with ok=false."""


class AgentUnavailable(ConnectionError):
    """The agent could not be reached (VM down, session not running, ...)."""


def _check_arg(a) -> str:
    s = str(a)
    if any(c in s for c in "\t\r\n"):
        raise ValueError(f"agent argument may not contain tabs/newlines: {s[:60]!r}")
    return s


class AgentClient:
    def __init__(self, host: str, port: int, token: str, timeout: float = DEFAULT_TIMEOUT):
        self.host, self.port, self.token = host, int(port), token
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = b""
        self._lock = threading.RLock()

    @classmethod
    def from_config(cls, cfg, timeout: float = DEFAULT_TIMEOUT) -> "AgentClient":
        return cls("127.0.0.1", cfg.agent_port, cfg.agent_token, timeout)

    # -- connection ----------------------------------------------------------
    def _connect(self, timeout: float):
        try:
            s = socket.create_connection((self.host, self.port), timeout=min(timeout, 5.0))
        except OSError as e:
            raise AgentUnavailable(f"agent not reachable at {self.host}:{self.port}: {e}") from None
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock, self._buf = s, b""

    def close(self):
        with self._lock:
            if self._sock:
                try:
                    self._sock.close()
                except OSError:
                    pass
            self._sock, self._buf = None, b""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _readline(self, deadline: float) -> bytes:
        while b"\n" not in self._buf:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("agent did not answer in time")
            self._sock.settimeout(left)
            chunk = self._sock.recv(1 << 20)
            if not chunk:
                raise ConnectionResetError("agent closed the connection")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line

    # -- requests ------------------------------------------------------------
    def call(self, cmd: str, *args, timeout: float | None = None, check: bool = True) -> dict:
        """Send one request and return the decoded reply dict.

        Raises AgentUnavailable on connection problems, AgentError if the agent
        replied ok=false (unless check=False), TimeoutError on timeout.
        """
        timeout = self.timeout if timeout is None else timeout
        line = "\t".join([_check_arg(self.token), _check_arg(cmd)] + [_check_arg(a) for a in args])
        payload = (line + "\n").encode("utf-8")
        with self._lock:
            for attempt in (0, 1):
                fresh = self._sock is None
                if fresh:
                    self._connect(timeout)
                deadline = time.monotonic() + timeout
                try:
                    self._sock.settimeout(timeout)
                    self._sock.sendall(payload)
                    raw = self._readline(deadline)
                    break
                except TimeoutError:
                    self.close()  # stream is now out of sync
                    raise
                except OSError as e:
                    self.close()
                    if fresh or attempt == 1:
                        raise AgentUnavailable(f"agent connection failed: {e}") from None
                    # stale pooled connection: retry once on a fresh one
        try:
            reply = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            self.close()
            raise AgentError(f"agent sent invalid JSON for {cmd!r}: {raw[:200]!r}") from None
        if not isinstance(reply, dict):
            raise AgentError(f"agent sent non-object reply for {cmd!r}")
        if check and not reply.get("ok"):
            raise AgentError(f"agent {cmd}: {reply.get('error') or 'failed'}")
        return reply

    # -- convenience wrappers --------------------------------------------------
    def ping(self, timeout: float = 3.0) -> dict:
        return self.call("ping", timeout=timeout)

    def list_windows(self) -> dict:
        return self.call("list")

    def launch(self, target: str, args: str = "", cwd: str = "") -> dict:
        return self.call("launch", target, args, cwd, timeout=30)

    def move(self, hwnd: int, x: int, y: int, w: int, h: int) -> dict:
        return self.call("move", hwnd, int(x), int(y), int(w), int(h))

    def show(self, hwnd: int, how: str) -> dict:
        if how not in ("minimize", "restore", "maximize", "hide", "show"):
            raise ValueError(how)
        return self.call("show", hwnd, how)

    def activate(self, hwnd: int) -> dict:
        return self.call("activate", hwnd)

    def close_window(self, hwnd: int) -> dict:
        return self.call("close", hwnd)

    def settitle(self, hwnd: int, text: str) -> dict:
        return self.call("settitle", hwnd, text)

    def refresh(self, hwnd: int) -> dict:
        return self.call("refresh", hwnd)

    def relayout(self, hwnd: int) -> dict:
        return self.call("relayout", hwnd)

    def apps(self, timeout: float = 240) -> list[dict]:
        return self.call("apps", timeout=timeout).get("apps") or []

    def put(self, filename: str, data: bytes) -> dict:
        if "/" in filename or "\\" in filename:
            raise ValueError("put takes a bare file name")
        return self.call("put", filename, base64.b64encode(data).decode(), timeout=120)

    def selfupdate(self, exe: bytes) -> dict:
        r = self.call("selfupdate", base64.b64encode(exe).decode(), timeout=120)
        self.close()  # agent restarts; next call reconnects
        return r

    def exec(self, cmdline: str, timeout: float = 120) -> dict:
        return self.call("exec", cmdline, timeout=timeout)

    def audio_sessions(self) -> list[dict]:
        """Windows audio sessions (agent 1.4): pid, system, state (1 = playing), mute, volume."""
        return self.call("audio").get("sessions") or []

    def audio_set(self, pid: int, mute: bool | None = None, volume: int | None = None) -> dict:
        """pid 0 = the system sounds session; None leaves a value as it is."""
        return self.call("audioset", int(pid), -1 if mute is None else int(bool(mute)),
                         -1 if volume is None else max(0, min(100, int(volume))))

    def toasts(self) -> dict:
        """Toast host window, the texts it shows, and the notification senders (agent 1.4)."""
        return self.call("toasts")

    def quit(self) -> dict:
        try:
            return self.call("quit", timeout=5, check=False)
        except (AgentUnavailable, TimeoutError):
            return {"ok": True}
        finally:
            self.close()

    def logoff(self) -> dict:
        try:
            return self.call("logoff", timeout=10, check=False)
        except (AgentUnavailable, TimeoutError):
            return {"ok": True}
        finally:
            self.close()

    def wait_ready(self, timeout: float, interval: float = 1.0, stop=None) -> dict | None:
        """Poll ping until it answers or timeout; returns the ping reply or None."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if stop is not None and stop():
                return None
            try:
                return self.ping()
            except (AgentUnavailable, AgentError, TimeoutError, OSError):
                self.close()
            time.sleep(interval)
        return None
