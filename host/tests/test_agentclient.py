"""AgentClient against the in-process mock agent."""

import base64
import unittest

import testutil  # noqa: F401
from mockagent import MockAgent, window
from winlink.agentclient import AgentClient, AgentError, AgentUnavailable


class AgentClientTest(unittest.TestCase):
    def setUp(self):
        self.mock = MockAgent("tok").start()
        self.c = AgentClient("127.0.0.1", self.mock.port, "tok", timeout=3)

    def tearDown(self):
        self.c.close()
        self.mock.stop()

    def test_ping_and_list(self):
        self.assertEqual(self.c.ping()["version"], "mock-1")
        self.mock.windows = [window(0x10), window(0x20, title="Ü tf8 – title")]
        r = self.c.list_windows()
        self.assertEqual([w["hwnd"] for w in r["windows"]], [0x10, 0x20])
        self.assertEqual(r["windows"][1]["title"], "Ü tf8 – title")
        # same connection reused
        self.assertEqual(len(self.mock.calls), 2)

    def test_bad_token(self):
        c = AgentClient("127.0.0.1", self.mock.port, "wrong", timeout=3)
        with self.assertRaises(AgentError):
            c.ping()
        self.assertFalse(c.call("ping", check=False)["ok"])
        c.close()

    def test_reconnect_after_drop(self):
        self.c.ping()
        self.mock.drop_next = True
        # the dropped request is retried once on a fresh connection
        self.assertTrue(self.c.ping()["ok"])

    def test_args_validated(self):
        with self.assertRaises(ValueError):
            self.c.launch("notepad.exe", "a\tb")
        with self.assertRaises(ValueError):
            self.c.put("dir/file", b"x")

    def test_launch_and_actions(self):
        self.mock.windows = [window(0x30)]
        self.assertGreater(self.c.launch(r"C:\x y\z.exe", '"a b"', "")["pid"], 0)
        self.assertEqual(self.mock.calls[-1], ("launch", r"C:\x y\z.exe", '"a b"', ""))
        self.c.move(0x30, 1, 2, 300, 400)
        self.c.show(0x30, "minimize")
        self.assertEqual(self.mock.windows[0]["state"], "minimized")
        self.assertTrue(self.c.relayout(0x30)["ok"])
        self.assertEqual(self.mock.calls[-1][:2], ("relayout", "48"))
        with self.assertRaises(AgentError):
            self.c.refresh(0x999)

    def test_large_reply(self):
        icon = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * 200_000).decode()
        self.mock.apps = [{"name": f"App {i}", "aumid": f"A.{i}!App", "icon": icon} for i in range(20)]
        apps = self.c.apps(timeout=10)
        self.assertEqual(len(apps), 20)

    def test_put_exec_quit(self):
        self.c.put("apps.ps1", b"Write-Output 1")
        self.assertEqual(self.mock.calls[-1][0], "put")
        self.assertEqual(base64.b64decode(self.mock.calls[-1][2]), b"Write-Output 1")
        self.assertEqual(self.c.exec("whoami")["output"], "ran: whoami")
        self.assertTrue(self.c.quit()["ok"])

    def test_unavailable(self):
        port = self.mock.port
        self.c.close()
        self.mock.stop()
        c = AgentClient("127.0.0.1", port, "tok", timeout=1)
        with self.assertRaises(AgentUnavailable):
            c.ping()
        self.assertIsNone(c.wait_ready(0.3, interval=0.1))
        self.mock = MockAgent("tok").start()  # for tearDown

    def test_timeout(self):
        self.mock.delay = 0.5
        c = AgentClient("127.0.0.1", self.mock.port, "tok", timeout=0.2)
        with self.assertRaises(TimeoutError):
            c.ping(timeout=0.2)
        self.mock.delay = 0
        self.assertTrue(c.ping()["ok"])  # recovers on a fresh connection
        c.close()


if __name__ == "__main__":
    unittest.main()
