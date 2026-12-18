"""Hang detection: a client that leaves server data unread is hung; an idle or reading one is not."""

import os
import socket
import subprocess
import sys
import time
import unittest

import testutil  # noqa: F401 - sets sys.path
from winlink import rdpwatch

CLIENT = """
import socket, sys, time
s = socket.create_connection(("127.0.0.1", int(sys.argv[1])))
print("up", flush=True)
while sys.argv[2] == "read":
    if not s.recv(65536):
        break
time.sleep(60)
"""


class HangWatchLogicTest(unittest.TestCase):
    def watch(self, samples, limit=5):
        it = iter(samples)
        return rdpwatch.HangWatch(1, 2, limit, probe=lambda pid, port, fd: next(it))

    def test_unread_data_without_progress_is_a_hang(self):
        w = self.watch([(100, 50, 7)] * 4)
        self.assertEqual(w.check(0), 0.0)      # first sight
        self.assertEqual(w.check(1), 0.0)      # stall starts
        self.assertEqual(w.check(4), 0.0)
        self.assertEqual(w.check(6.5), 5.5)
        self.assertEqual(w.unread, 100)

    def test_progress_or_empty_queue_is_not(self):
        w = self.watch([(100, 50, 7), (100, 50, 7), (900, 60, 7), (900, 60, 7), (0, 960, 7), (0, 960, 7),
                        None, None, (5, 960, 7)])   # None twice: the lost socket is looked up again
        for t in range(0, 70, 10):
            self.assertEqual(w.check(t), 0.0, t)

    def test_reset_and_disabled(self):
        w = self.watch([(1, 0, 7)] * 5)
        w.check(0), w.check(1)
        w.reset()
        self.assertEqual(w.check(100), 0.0)
        self.assertEqual(w.check(106), 6.0)
        self.assertEqual(self.watch([(1, 0, 7)] * 3, limit=0).check(1000), 0.0)


class LiveSocketTest(unittest.TestCase):
    def setUp(self):
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(2)
        self.port = self.srv.getsockname()[1]
        self.procs, self.peers = [], []

    def tearDown(self):
        for p in self.procs:
            p.kill()
            p.wait()
            p.stdout.close()
        for s in self.peers + [self.srv]:
            s.close()

    def client(self, mode):
        p = subprocess.Popen([sys.executable, "-c", CLIENT, str(self.port), mode], stdout=subprocess.PIPE)
        self.procs.append(p)
        self.assertEqual(p.stdout.readline().strip(), b"up")
        peer, _ = self.srv.accept()
        self.peers.append(peer)
        return p, peer

    def test_progress_of_a_child(self):
        p, peer = self.client("sleep")
        unread, consumed, fd = rdpwatch.read_progress(p.pid, self.port)
        self.assertEqual((unread, consumed), (0, 0))
        peer.sendall(b"x" * 3000)
        time.sleep(0.2)
        self.assertEqual(rdpwatch.read_progress(p.pid, self.port, fd), (3000, 0, fd))
        self.assertIsNone(rdpwatch.read_progress(p.pid, self.port + 1))
        self.assertIsNone(rdpwatch.read_progress(os.getpid(), self.port + 1))

    def test_reader_is_healthy_sleeper_is_hung(self):
        reader, rpeer = self.client("read")
        sleeper, speer = self.client("sleep")
        wr = rdpwatch.HangWatch(reader.pid, self.port, 0.3)
        ws = rdpwatch.HangWatch(sleeper.pid, self.port, 0.3)
        hung = 0.0
        end = time.monotonic() + 3
        while time.monotonic() < end and not hung:
            rpeer.sendall(b"x" * 500)
            speer.sendall(b"x" * 500)
            time.sleep(0.05)
            self.assertEqual(wr.check(), 0.0)
            hung = ws.check()
        self.assertGreaterEqual(hung, 0.3)

    def test_wait_or_kill_hung(self):
        p, peer = self.client("sleep")
        peer.sendall(b"x")
        seen = []
        rc = rdpwatch.wait_or_kill_hung(p, self.port, 0.2, interval=0.05,
                                        on_hang=lambda t, n: seen.append(n))
        self.assertEqual((rc, seen), (-9, [1]))


if __name__ == "__main__":
    unittest.main()
