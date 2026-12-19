"""xfreerdp argument building, exit classification, and the daemon state machine with fakes.

The daemon test uses: the mock agent, a fake VM module, a fake X11 backend and a
fake `xfreerdp` (a Python script that reads /args-from:fd:N and then sleeps).
"""

import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

import testutil
from mockagent import MockAgent, window
from winlink import session
from winlink.x11 import XWin

FAKE_RDP = textwrap.dedent("""\
    #!{py}
    import os, sys, time, json
    fd = int(sys.argv[1].split(":")[-1])
    args = os.read(fd, 65536).decode().splitlines()
    out = os.environ.get("FAKE_RDP_OUT")
    if out:
        with open(out, "w") as f:
            json.dump({{"argv": sys.argv, "args": args}}, f)
    mode = os.environ.get("FAKE_RDP_MODE", "run")
    if mode == "auth":
        print("[ERROR][com.freerdp.core] - [nla] ERRCONNECT_LOGON_FAILURE [0x00020014]", flush=True)
        sys.exit(134)
    print("[INFO] connected", flush=True)
    if mode == "hang":      # connect like a client, then never read (a deadlocked xfreerdp)
        import socket
        port = int(next(x for x in args if x.startswith("/v:")).rsplit(":", 1)[1])
        conn = socket.create_connection(("127.0.0.1", port))
    time.sleep(60)
""")


class ArgsTest(unittest.TestCase):
    def test_rail_args(self):
        cfg = testutil.fake_cfg()
        a = session.build_rdp_args(cfg, "rail", 125, home="/home/u")
        self.assertIn("/v:127.0.0.1:33890", a)
        self.assertIn("/u:user", a)
        self.assertIn("/p:s3cr3t pw!", a)
        self.assertIn(r"/app:program:C:\ProgramData\winlink\winlink-agent.exe,name:winlink,hidef:on", a)
        self.assertIn("/drive:home,/home/u", a)
        self.assertIn("/scale-desktop:125", a)
        self.assertIn("/scale:140", a)
        self.assertIn("-grab-keyboard", a)
        self.assertIn("/cert:ignore", a)
        self.assertIn("-grab-mouse", a)
        self.assertIn("/tune:FreeRDP_SynchronousDynamicChannels:true", a)
        self.assertFalse(any(x.startswith("/wm-class") for x in a))
        r = session.redact(a)
        self.assertNotIn("s3cr3t", " ".join(r))
        self.assertIn("/p:***", r)

    def test_options(self):
        cfg = testutil.fake_cfg(_extra={"rdp_extra_args": "/network:lan +async-update",
                                        "rdp_gfx": "false", "rdp_cert": "tofu", "rdp_share_root": True})
        a = session.build_rdp_args(cfg, "desktop", 100, home="/h", screen=(2000, 1000))
        self.assertNotIn("/gfx", a)
        self.assertFalse(any(x.startswith("/tune") for x in a))
        self.assertIn("-grab-mouse", a)
        cfg2 = testutil.fake_cfg(_extra={"rdp_sync_channels": False})
        b = session.build_rdp_args(cfg2, "rail", 100, home="/h")
        self.assertIn("/gfx", b)
        self.assertFalse(any(x.startswith("/tune") for x in b))
        self.assertIn("/cert:tofu", a)
        self.assertIn("/drive:root,/", a)
        self.assertEqual(a[-2:], ["/network:lan", "+async-update"])
        self.assertIn("/size:1700x850", a)
        self.assertFalse(any(x.startswith("/app") for x in a))

    def test_audio_options(self):
        a = session.build_rdp_args(testutil.fake_cfg(), "rail", 100, home="/h")
        self.assertIn("/sound", a)
        self.assertNotIn("/microphone", a)
        cfg = testutil.fake_cfg(_extra={"rdp_sound": False, "rdp_microphone": True})
        a = session.build_rdp_args(cfg, "desktop", 100, home="/h")
        self.assertNotIn("/sound", a)
        self.assertIn("/microphone", a)

    def test_scale_options(self):
        self.assertEqual(session.scale_options(100), ["/scale-desktop:100", "/scale:100"])
        self.assertEqual(session.scale_options(150), ["/scale-desktop:150", "/scale:140"])
        self.assertEqual(session.scale_options(200), ["/scale-desktop:200", "/scale:180"])
        self.assertEqual(session.scale_options(50), ["/scale-desktop:100", "/scale:100"])
        self.assertEqual(session.resolve_scale(testutil.fake_cfg(_extra={"scale": "1.5"})), 150)
        self.assertEqual(session.resolve_scale(testutil.fake_cfg(_extra={"scale": "175%"})), 175)

    def test_opt(self):
        cfg = testutil.fake_cfg(_extra={"flag": "yes", "num": "3"})
        self.assertTrue(session.opt(cfg, "flag", False))
        self.assertEqual(session.opt(cfg, "num", 1), 3)
        self.assertEqual(session.opt(cfg, "missing", "d"), "d")
        self.assertEqual(session.opt(cfg, "idle_minutes", 0), 30)

    def test_classify(self):
        c = session.classify_exit
        self.assertEqual(c(134, ["x - [nla]: ERRCONNECT_LOGON_FAILURE [0x00020014]"])[0], "auth")
        self.assertEqual(c(131, ["[ERROR] - [get_next_addrinfo]: ERRCONNECT_CONNECT_FAILED"])[0], "transport")
        self.assertEqual(c(23, ["[CommandLineParseArgumentsA]: Failed at index 2: Unexpected keyword"])[0], "args")
        self.assertEqual(c(1, ["RAIL exec error: execResult=RAIL_EXEC_E_NOT_IN_ALLOWLIST"])[0], "rail")
        self.assertEqual(c(5, ["ERRINFO_DISCONNECTED_BY_OTHERCONNECTION"])[0], "replaced")
        self.assertEqual(c(0, [])[0], "ok")
        self.assertEqual(c(9, ["whatever"])[0], "unknown")
        self.assertIn("password", c(134, ["ERRCONNECT_LOGON_FAILURE"])[1])


class FakeVM:
    def __init__(self):
        self.running = False
        self.started = 0
        self.stopped = 0
        self.paused = False
        self.calls = []

    def is_running(self):
        return self.running

    def start(self, wait=True, timeout=180):
        self.running = True
        self.started += 1

    def stop(self, timeout=90, force=False):
        self.running = False
        self.stopped += 1

    def wait_rdp(self, timeout):
        return self.running

    def pause(self):
        self.calls.append("pause")
        if self.paused or not self.running:
            return False
        self.paused = True
        return True

    def resume(self):
        self.calls.append("resume")
        if not self.paused:
            return False
        self.paused = False
        return True


class FakeX11:
    """X side derived from the mock agent's windows (as RAIL would present them)."""

    def __init__(self, daemon, mock):
        self.d, self.mock = daemon, mock
        self.overrides = {}     # hwnd -> dict of XWin overrides
        self.withdrawn, self.desktop = [], {}

    def windows_matching(self, pred):
        out = []
        for w in self.mock.windows:
            o = dict(xid=0x400000 + w["hwnd"], res_name="RAIL", res_class=f"RAIL:{w['hwnd']:08X}",
                     pid=self.d.proc.pid if self.d.proc else 0, title=w["title"], x=w["x"], y=w["y"],
                     w=w["w"], h=w["h"], mapped=w["state"] != "minimized",
                     wm_state=3 if w["state"] == "minimized" else 1)
            o.update(self.overrides.get(w["hwnd"], {}))
            out.append(XWin(**o))
        return [x for x in out if pred((x.res_name, x.res_class))]

    def screen_size(self):
        return (2560, 1600)

    def workarea(self):
        return (0, 0, 2560, 1545)

    def withdraw(self, xid):
        self.withdrawn.append(xid)
        return True

    def set_desktop_file(self, xid, name):
        self.desktop[xid] = name
        return True

    def close(self):
        pass


class DaemonTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state, self.run = root / "state", root / "run"
        self.state.mkdir()
        self.run.mkdir()
        self._paths = session.paths
        session.paths = lambda: (self.state, self.run)
        self.fake = root / "xfreerdp-fake"
        self.fake.write_text(FAKE_RDP.format(py=sys.executable))
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IXUSR)
        self.out = root / "rdp-args.json"
        os.environ["FAKE_RDP_OUT"] = str(self.out)
        os.environ.pop("FAKE_RDP_MODE", None)
        self.mock = MockAgent("tok").start()
        cfg = testutil.fake_cfg(agent_port=self.mock.port, _extra={"scale": "100", "agent_timeout": 5})
        self.vm = FakeVM()
        self.d = session.Daemon(cfg, vm_module=self.vm, rdp_binary=str(self.fake))
        self.x = FakeX11(self.d, self.mock)
        self.d._x11_factory = lambda: self.x
        self.d.rec.policy.settle = 0.0

    def tearDown(self):
        if self.d.proc and self.d.proc.poll() is None:
            self.d.proc.kill()
            self.d.proc.wait()
        self.d.agent.close()
        self.mock.stop()
        session.paths = self._paths
        os.environ.pop("FAKE_RDP_OUT", None)
        os.environ.pop("FAKE_RDP_MODE", None)
        self.tmp.cleanup()

    def tick_until(self, state, n=20):
        for _ in range(n):
            self.d.tick()
            if self.d.state == state:
                return
            time.sleep(0.05)
        self.fail(f"state {self.d.state} != {state} (error: {self.d.error})")

    def test_lifecycle(self):
        self.assertEqual(self.d.handle({"cmd": "status"})["state"], "idle")
        self.d.tick()
        self.assertEqual(self.vm.started, 0)  # nothing wanted -> VM untouched
        self.assertTrue(self.d.handle({"cmd": "ensure"})["ok"])
        self.tick_until("running")
        self.assertEqual(self.vm.started, 1)
        # secrets went through the fd, not argv
        import json
        rec = json.loads(self.out.read_text())
        self.assertEqual(len(rec["argv"]), 2)
        self.assertTrue(rec["argv"][1].startswith("/args-from:fd:"))
        self.assertIn("/p:s3cr3t pw!", rec["args"])
        with open(f"/proc/{self.d.proc.pid}/cmdline", "rb") as f:
            self.assertNotIn(b"s3cr3t", f.read())

        # reconcile: Linux minimized a window -> Windows follows
        self.mock.windows = [window(0x10)]
        self.x.overrides[0x10] = {"wm_state": 3, "mapped": False}
        self.d.tick()
        self.d.tick()
        self.assertIn(("show", str(0x10), "minimize"), self.mock.calls)
        snap = self.d.handle({"cmd": "windows"})
        self.assertEqual(snap["links"][0]["hwnd"], 0x10)
        self.assertEqual(self.d.handle({"cmd": "status"})["windows"], 1)

        # ghost: X window for a vanished HWND is withdrawn (never killed)
        self.x.overrides.clear()
        self.mock.windows = []
        orig = self.x.windows_matching
        self.x.windows_matching = lambda pred: orig(pred) + [XWin(
            xid=0x777, res_name="RAIL", res_class="RAIL:00000099", pid=self.d.proc.pid,
            mapped=True, wm_state=1)]
        self.d.rec.policy.ghost_after = 0.0
        self.d.tick()
        self.assertIn(0x777, self.x.withdrawn)
        self.x.windows_matching = orig

        # launch goes through the daemon
        r = self.d.handle({"cmd": "launch", "target": "shell:AppsFolder\\X!App", "args": "", "app": "x-1"})
        self.assertTrue(r["ok"])
        self.assertIn(r["pid"], self.d.recent_launches)

        # stop: open windows block a plain stop
        self.mock.windows = [window(0x20)]
        self.d.tick()
        r = self.d.handle({"cmd": "stop-session"})
        self.assertFalse(r["ok"])
        proc = self.d.proc
        self.mock.on_quit = lambda cmd: proc.terminate()
        r = self.d.handle({"cmd": "stop-session", "force": True})
        self.assertTrue(r["ok"])
        self.assertEqual(self.last_call(), "logoff")  # windows open -> logoff
        self.d.tick()
        self.assertEqual(self.d.state, "idle")
        self.assertIsNone(self.d.proc)

    def last_call(self):
        # the one-off cursor-size exec runs on its own thread and may land after any call
        return [c[0] for c in self.mock.calls if c[0] != "exec"][-1]

    def test_full_desktop_session_is_signed_out(self):
        # RAIL reattached to a session left over from `winlink desktop`: explorer shell present
        self.d.handle({"cmd": "ensure"})
        self.tick_until("running")
        self.mock.windows = [window(0x50, title="", exe=r"C:\Windows\explorer.exe", **{"class": "Shell_TrayWnd"})]
        self.d.tick()
        self.assertEqual(self.last_call(), "logoff")
        # ... but never with user windows open: report instead
        self.d.tick()
        self.mock.windows.append(window(0x60))
        self.d.agent_info = {"pid": 4242}
        self.d.reconcile_once()
        self.assertIn("full-desktop", self.d.error)

    def test_launch_is_async(self):
        self.d.handle({"cmd": "ensure"})
        self.tick_until("running")
        self.mock.delay = 1.0  # e.g. ShellExecuteEx blocked by a UAC prompt
        t0 = time.monotonic()
        r = self.d.handle({"cmd": "launch", "target": "x.exe", "wait": 0.2})
        self.assertTrue(r["ok"])
        self.assertTrue(r.get("pending"))
        self.assertLess(time.monotonic() - t0, 0.9)
        self.mock.delay = 0

    def test_hung_client_is_killed_and_restarted(self):
        import socket
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        self.addCleanup(srv.close)
        self.d.cfg.rdp_port = srv.getsockname()[1]
        self.d.cfg._extra["rdp_hang_seconds"] = 0.3
        os.environ["FAKE_RDP_MODE"] = "hang"
        self.d.handle({"cmd": "ensure"})
        self.tick_until("running")
        first = self.d.proc
        peer, _ = srv.accept()
        self.addCleanup(peer.close)
        for _ in range(10):                      # connected, nothing to read: not a hang
            self.d.tick()
            time.sleep(0.05)
        self.assertIs(self.d.proc, first)
        self.assertIsNone(first.poll())
        peer.sendall(b"x" * 1000)                # data the client never reads
        end = time.monotonic() + 5
        while self.d.proc is first and time.monotonic() < end:
            self.d.tick()
            time.sleep(0.05)
        self.assertEqual(first.poll(), -9)
        os.environ["FAKE_RDP_MODE"] = "run"
        self.tick_until("running")               # restarted at once, session still wanted
        self.assertIsNot(self.d.proc, first)
        self.assertTrue(self.d.wanted)

    def test_auth_failure_is_reported_not_retried(self):
        os.environ["FAKE_RDP_MODE"] = "auth"
        self.d.handle({"cmd": "ensure"})
        for _ in range(30):
            self.d.tick()
            if self.d.state == "error":
                break
            time.sleep(0.1)
        self.assertEqual(self.d.state, "error")
        self.assertIn("LOGON_FAILURE", self.d.error)
        self.assertFalse(self.d.wanted)
        self.d.tick()
        self.assertIsNone(self.d.proc)  # no restart loop

    def test_vm_stopped_externally_drops_session(self):
        self.d.handle({"cmd": "ensure"})
        self.tick_until("running")
        self.vm.running = False
        self.d.proc.terminate()
        self.d.proc.wait()
        for _ in range(3):
            self.d.tick()
        self.assertFalse(self.d.wanted)
        self.assertEqual(self.vm.started, 1)  # not restarted behind the user's back

    def test_start_right_after_stop(self):
        self.d.handle({"cmd": "ensure"})
        self.tick_until("running")
        proc = self.d.proc

        def on_quit(cmd):
            self.d.proc_log.append("[ERROR][com.freerdp.core] - ERRINFO_LOGOFF_BY_USER [0x0001000C]")
            proc.terminate()
        self.mock.on_quit = on_quit
        self.assertTrue(self.d.handle({"cmd": "stop-session"})["ok"])
        self.assertTrue(self.d.handle({"cmd": "ensure"})["ok"])     # before the daemon saw the exit
        self.mock.on_quit = None
        self.tick_until("running")
        self.assertTrue(self.d.wanted)
        self.assertIsNot(self.d.proc, proc)

    def test_idle_policy(self):
        self.d.cfg.idle_minutes = 0.001  # 60 ms
        self.d.cfg._extra["idle_shutdown_vm"] = True
        self.d.handle({"cmd": "ensure"})
        self.tick_until("running")
        proc = self.d.proc
        self.mock.on_quit = lambda cmd: proc.terminate()
        time.sleep(0.1)
        self.d.tick()
        self.assertEqual(self.last_call(), "logoff")
        self.assertFalse(self.d.wanted)
        self.assertEqual(self.vm.stopped, 1)

    def test_host_sleep_pauses_vm_and_keeps_session(self):
        self.d.handle({"cmd": "ensure"})
        self.tick_until("running")
        proc = self.d.proc
        self.d._before_host_sleep()
        self.assertTrue(self.vm.paused)
        n = len(self.mock.calls)
        self.d.agent_deadline = 0.0             # the timeout would expire during the sleep
        for _ in range(3):
            self.d.tick()
        # nothing is asked of a paused guest
        self.assertEqual([c[0] for c in self.mock.calls[n:] if c[0] != "exec"], [])
        self.assertEqual(self.d.state, "running")
        self.d._after_host_wake()
        self.assertFalse(self.vm.paused)
        self.assertFalse(self.d.sleeping)
        self.d.tick()
        # clock check right after the wake-up (the one-off cursor-size exec runs on its own
        # thread and may land anywhere around it)
        after = [c[0] for c in self.mock.calls[n:] if c[0] != "exec"]
        self.assertEqual(after[0], "ping")
        self.assertEqual(self.d.state, "running")
        self.assertIs(self.d.proc, proc)
        self.assertIsNone(proc.poll())

    def test_host_sleep_without_vm(self):
        self.d._before_host_sleep()
        self.d._after_host_wake()
        self.assertEqual(self.vm.calls, [])
        self.assertFalse(self.d.sleeping)

    def _run_clock(self, offset, **extra):
        from winlink import guest
        jobs = []

        def run_job(ag, cfg, script, timeout=300):
            jobs.append(script)
            self.mock.clock_offset = 0.0
            return ""
        orig, guest.run_job = guest.run_job, run_job
        self.addCleanup(setattr, guest, "run_job", orig)
        self.d.cfg._extra.update(extra)
        self.mock.clock_offset = offset
        self.d.handle({"cmd": "ensure"})
        self.tick_until("running")
        for _ in range(100):
            if not self.d.clock_busy:
                break
            time.sleep(0.02)
        return jobs

    def test_clock_is_corrected_after_guest_fell_behind(self):
        jobs = self._run_clock(-3600.0)
        self.assertEqual(len(jobs), 1)
        ms = int(jobs[0].split("FromMilliseconds(")[1].split(")")[0])
        self.assertAlmostEqual(ms, 3600_000, delta=2000)
        self.d.last_ping = float("-inf")
        self.d.tick()
        self.assertEqual(len(jobs), 1)

    def test_clock_within_tolerance_is_left_alone(self):
        self.assertEqual(self._run_clock(-2.0), [])

    def test_clock_sync_can_be_disabled(self):
        self.assertEqual(self._run_clock(-3600.0, clock_sync=False), [])

    def test_old_agent_without_clock(self):
        self.assertEqual(self._run_clock(None), [])
        self.assertTrue(self.d.clock_warned)

    def test_control_socket(self):
        self.d._serve()
        try:
            self.assertTrue(session.daemon_running())
            r = session.request({"cmd": "status"})
            self.assertEqual(r["state"], "idle")
            self.assertFalse(session.request({"cmd": "bogus"})["ok"])
            mode = stat.S_IMODE(os.stat(session.control_socket_path()).st_mode)
            self.assertEqual(mode & 0o077, 0)
        finally:
            self.d.server.shutdown()
            self.d.server.server_close()

    def test_desktop_marker_blocks_ensure(self):
        session.desktop_marker().write_text(f"{os.getpid()}\n")
        r = self.d.handle({"cmd": "ensure"})
        self.assertFalse(r["ok"])
        session.desktop_marker().write_text("999999999\n")  # stale pid
        self.assertTrue(self.d.handle({"cmd": "ensure"})["ok"])


if __name__ == "__main__":
    unittest.main()
