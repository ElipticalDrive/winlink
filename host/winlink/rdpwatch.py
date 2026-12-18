"""Hang detection for the FreeRDP client.

xfreerdp can deadlock (seen with 3.32: its RemoteApp and graphics threads take the X display
lock and the graphics lock in opposite orders).  The process then stays alive and keeps its
windows, but paints nothing, answers no close request and reads nothing from the server.

The last point is what is measured here: a healthy client reads its RDP connection within
milliseconds.  `HangWatch.check()` duplicates the client's socket (pidfd_getfd; allowed for
our own child), and reports a hang when bytes have been waiting unread for `limit` seconds
while the count of bytes the client has consumed did not move.  A connection with nothing to
read (idle session, paused VM) never counts as hung.
"""

from __future__ import annotations

import ctypes
import fcntl
import os
import socket
import struct
import termios
import time

_SYS_PIDFD_GETFD = 438          # same number on every Linux architecture
_TCP_INFO_BYTES_RECEIVED = 128  # offset of tcpi_bytes_received in struct tcp_info (Linux >= 4.1)

_libc = None


def _pidfd_getfd(pidfd: int, target_fd: int) -> int:
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
    fd = _libc.syscall(_SYS_PIDFD_GETFD, pidfd, target_fd, 0)
    if fd < 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))
    return fd


def socket_progress(sock: socket.socket) -> tuple[int, int]:
    """(bytes waiting unread, bytes the owner has read so far) of a connected TCP socket."""
    unread = struct.unpack("i", fcntl.ioctl(sock.fileno(), termios.FIONREAD, b"\0" * 4))[0]
    info = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, _TCP_INFO_BYTES_RECEIVED + 8)
    received = struct.unpack_from("Q", info, _TCP_INFO_BYTES_RECEIVED)[0]
    return unread, received - unread


def read_progress(pid: int, port: int, fd_hint: int | None = None) -> tuple[int, int, int] | None:
    """(unread, consumed, fd number) for `pid`'s TCP connection to 127.0.0.1:`port`.

    None when the process has no such connection (yet), is gone, or may not be inspected.
    """
    try:
        pidfd = os.pidfd_open(pid)
    except (OSError, AttributeError):
        return None
    try:
        if fd_hint is not None:
            candidates = [fd_hint]
        else:
            candidates = []
            for name in os.listdir(f"/proc/{pid}/fd"):
                try:
                    if os.readlink(f"/proc/{pid}/fd/{name}").startswith("socket:"):
                        candidates.append(int(name))
                except OSError:
                    pass
        for n in sorted(candidates):
            try:
                dup = _pidfd_getfd(pidfd, n)
            except OSError:
                continue
            # Our duplicate is closed again right away: it must not keep the connection
            # open after the client exits.
            with socket.socket(fileno=dup) as s:
                try:
                    if s.family not in (socket.AF_INET, socket.AF_INET6) or s.type != socket.SOCK_STREAM:
                        continue
                    if s.getpeername()[1] != port:
                        continue
                    unread, consumed = socket_progress(s)
                except (OSError, struct.error):
                    continue
                return unread, consumed, n
        return None
    except OSError:
        return None
    finally:
        os.close(pidfd)


class HangWatch:
    """Tracks one client process; `check()` returns seconds stalled once that exceeds `limit`."""

    def __init__(self, pid: int, port: int, limit: float, probe=read_progress):
        self.pid, self.port, self.limit = pid, port, float(limit)
        self._probe = probe
        self._fd: int | None = None
        self._consumed = -1
        self._since: float | None = None
        self.unread = 0

    def reset(self):
        """Forget the stall so far (after a host sleep, a debugger stop, ...)."""
        self._since = None

    def check(self, now: float | None = None) -> float:
        """0.0 while the client is fine, else how long (> limit) it has not read pending data."""
        if self.limit <= 0:
            return 0.0
        now = time.monotonic() if now is None else now
        r = self._probe(self.pid, self.port, self._fd)
        if r is None and self._fd is not None:   # reconnected (+auto-reconnect): new socket
            self._fd = None
            r = self._probe(self.pid, self.port, None)
        if r is None:
            self._since = None
            return 0.0
        unread, consumed, self._fd = r
        self.unread = unread
        if unread <= 0 or consumed != self._consumed:
            self._consumed = consumed
            self._since = None
            return 0.0
        if self._since is None:
            self._since = now
            return 0.0
        stalled = now - self._since
        return stalled if stalled >= self.limit else 0.0


def wait_or_kill_hung(proc, port: int, limit: float, interval: float = 1.0, on_hang=None) -> int:
    """`proc.wait()` that kills a hung client; returns its exit code."""
    import subprocess
    watch = HangWatch(proc.pid, port, limit)
    while True:
        try:
            return proc.wait(interval)
        except subprocess.TimeoutExpired:
            pass
        stalled = watch.check()
        if stalled:
            if on_hang:
                on_hang(stalled, watch.unread)
            proc.kill()
            return proc.wait()
