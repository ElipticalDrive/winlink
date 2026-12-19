"""In-process mock of the winlink guest agent (same TCP/tab/JSON-line protocol).

Used by the unit tests; can also be run standalone for manual CLI testing:
    python3 host/tests/mockagent.py --port 47799 --token test
"""

from __future__ import annotations

import json
import socketserver
import threading
import time


class MockAgent:
    def __init__(self, token: str = "tok", port: int = 0):
        self.token = token
        self.windows: list[dict] = []
        self.apps: list[dict] = []
        self.calls: list[tuple] = []
        self.foreground = 0
        self.next_pid = 5000
        self.drop_next = False      # close the connection instead of answering once
        self.delay = 0.0
        self.on_quit = None         # callback when quit/logoff is received
        self.clock_offset = 0.0     # guest clock minus host clock, seconds (None: old agent, no clock)
        agent = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                while True:
                    line = self.rfile.readline()
                    if not line:
                        return
                    if agent.drop_next:
                        agent.drop_next = False
                        return
                    if agent.delay:
                        import time
                        time.sleep(agent.delay)
                    parts = line.decode("utf-8").rstrip("\n").split("\t")
                    resp = agent.dispatch(parts)
                    self.wfile.write((json.dumps(resp) + "\n").encode())
                    if parts[1:2] == ["quit"]:
                        return

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = Server(("127.0.0.1", port), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def dispatch(self, parts: list[str]) -> dict:
        if len(parts) < 2 or parts[0] != self.token:
            return {"ok": False, "error": "bad token"}
        cmd, args = parts[1], parts[2:]
        self.calls.append((cmd, *args))
        if cmd == "ping":
            r = {"ok": True, "version": "mock-1", "pid": 4242, "session": 2, "user": "user", "remote": True}
            if self.clock_offset is not None:
                r["time"] = int((time.time() + self.clock_offset) * 1000)
            return r
        if cmd == "list":
            return {"ok": True, "foreground": self.foreground, "windows": self.windows}
        if cmd == "launch":
            self.next_pid += 1
            return {"ok": True, "pid": self.next_pid}
        if cmd in ("move", "show", "activate", "close", "settitle", "refresh",
                   "relayout"):
            h = int(args[0]) if args else 0
            w = next((w for w in self.windows if w["hwnd"] == h), None)
            if w is None:
                return {"ok": False, "error": "no such window"}
            if cmd == "move":
                w["x"], w["y"], w["w"], w["h"] = map(int, args[1:5])
            elif cmd == "show":
                w["state"] = {"minimize": "minimized", "maximize": "maximized"}.get(args[1], "normal")
            return {"ok": True}
        if cmd == "apps":
            return {"ok": True, "apps": self.apps}
        if cmd == "put":
            return {"ok": True}
        if cmd == "selfupdate":
            return {"ok": True}
        if cmd == "exec":
            return {"ok": True, "code": 0, "output": f"ran: {args[0] if args else ''}"}
        if cmd in ("quit", "logoff"):
            if self.on_quit:
                self.on_quit(cmd)
            return {"ok": True}
        return {"ok": False, "error": f"unknown command {cmd}"}


def window(hwnd: int, title: str = "Untitled - Notepad", exe: str = r"C:\Windows\System32\notepad.exe",
           x=100, y=100, w=800, h=600, state="normal", **kw) -> dict:
    d = {"hwnd": hwnd, "pid": 1234, "exe": exe, "title": title, "class": "Notepad",
         "x": x, "y": y, "w": w, "h": h, "fx": x + 7, "fy": y, "fw": w - 14, "fh": h - 7,
         "state": state, "style": 0x14CF0000, "exstyle": 0x100, "owner": 0, "cloaked": False,
         "aumid": ""}
    d.update(kw)
    return d


if __name__ == "__main__":
    import argparse
    import time
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=47799)
    p.add_argument("--token", default="test")
    a = p.parse_args()
    m = MockAgent(a.token, a.port).start()
    m.windows = [window(0x1001)]
    print(f"mock agent on 127.0.0.1:{m.port}")
    while True:
        time.sleep(3600)
