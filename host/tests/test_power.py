"""Host sleep hook: logind signal parsing and the watcher loop with a fake monitor."""

import sys
import threading
import time
import unittest

import testutil  # noqa: F401
from winlink import power

SLEEP = "/org/freedesktop/login1: org.freedesktop.login1.Manager.PrepareForSleep (true,)"
WAKE = "/org/freedesktop/login1: org.freedesktop.login1.Manager.PrepareForSleep (false,)"


class ParseTest(unittest.TestCase):
    def test_parse(self):
        self.assertIs(power.parse_signal(SLEEP), True)
        self.assertIs(power.parse_signal(WAKE + "\n"), False)
        self.assertIsNone(power.parse_signal("Monitoring signals on object /org/freedesktop/login1"))
        self.assertIsNone(power.parse_signal(
            "/org/freedesktop/login1: org.freedesktop.login1.Manager.PrepareForShutdown (true,)"))
        self.assertIsNone(power.parse_signal(
            "/org/freedesktop/login1: org.freedesktop.login1.Manager.SessionNew ('3', objectpath '/x')"))


class WatcherTest(unittest.TestCase):
    def watcher(self, lines, before=None, after=None):
        script = "import sys, time\n" + "".join(f"print({l!r}, flush=True)\n" for l in lines) + "time.sleep(30)\n"
        self.events = []
        self.done = threading.Event()

        def on_sleep():
            self.events.append(("sleep", self.w._inhibitor is not None and self.w._inhibitor.poll() is None))
            if before:
                before()

        def on_wake():
            self.events.append(("wake", self.w._inhibitor is None))
            if after:
                after()
            self.done.set()
        self.w = power.SleepWatcher(on_sleep, on_wake, monitor_cmd=[sys.executable, "-c", script],
                                    inhibit_cmd=["cat"])
        self.addCleanup(self.w.stop)
        return self.w.start()

    def test_lock_is_held_until_the_hook_is_done_and_retaken_after_wake(self):
        w = self.watcher(["noise", SLEEP, WAKE])
        self.assertTrue(self.done.wait(10))
        self.assertEqual(self.events, [("sleep", True), ("wake", True)])
        for _ in range(100):
            if w._inhibitor is not None:
                break
            time.sleep(0.02)
        self.assertIsNone(w._inhibitor.poll())      # lock is back for the next sleep
        lock = w._inhibitor
        w.stop()
        self.assertIsNotNone(lock.poll())
        self.assertIsNotNone(w._monitor.poll())

    def test_failing_hook_still_releases_the_lock(self):
        def boom():
            raise RuntimeError("qmp is gone")
        self.watcher([SLEEP, WAKE], before=boom)
        self.assertTrue(self.done.wait(10))
        self.assertEqual(self.events, [("sleep", True), ("wake", True)])

    def test_missing_tool_disables_the_hook(self):
        w = power.SleepWatcher(lambda: None, lambda: None, monitor_cmd=["/nonexistent/gdbus"], inhibit_cmd=[])
        w.start()
        w._thread.join(5)
        self.assertFalse(w._thread.is_alive())
        w.stop()


if __name__ == "__main__":
    unittest.main()
