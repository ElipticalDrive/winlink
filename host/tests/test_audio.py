"""Per-app volume control: session grouping, the sync rule, the bridge (fake sound server)."""

import tempfile
import unittest
from pathlib import Path

import testutil  # noqa: F401  (sys.path)
from winlink import audio
from winlink.apps import AppIndex, AppStore


def sess(pid, exe="", state=1, mute=False, volume=100, system=False, aumid=""):
    return {"pid": pid, "exe": exe, "state": state, "mute": mute, "volume": volume,
            "system": system, "aumid": aumid}


class FakeStreams:
    """Stands in for PulseStreams: remembers what was asked, `host` is what the user sees."""

    def __init__(self):
        self.streams = {}
        self.host = {}
        self.created = []
        self.closed = False

    def ensure(self, key, name, app_id="", icon=""):
        if key not in self.streams:
            self.streams[key] = {"name": name, "app_id": app_id, "corked": True}
            self.host.setdefault(key, (False, 100))
            self.created.append(key)
        return True

    def remove(self, key):
        self.streams.pop(key, None)
        self.host.pop(key, None)

    def set_corked(self, key, corked):
        self.streams[key]["corked"] = corked

    def feed(self):
        pass

    def states(self):
        return dict(self.host)

    def set_state(self, key, state):
        self.host[key] = state

    def close(self):
        self.closed = True
        self.streams.clear()


class FakeAgent:
    def __init__(self):
        self.sessions = []
        self.sets = []

    def audio_sessions(self):
        return [dict(s) for s in self.sessions]

    def audio_set(self, pid, mute=None, volume=None):
        self.sets.append((pid, mute, volume))
        for s in self.sessions:
            if (s["system"] and pid == 0) or (not s["system"] and s["pid"] == pid):
                s["mute"], s["volume"] = mute, volume


class GroupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = AppStore(Path(self.tmp.name))
        self.store.data["apps"] = {"Vendor.Player_x!App": {"aumid": "Vendor.Player_x!App", "name": "Player",
                                                         "slug": "player-abc123", "icon": "/i/p.png"}}
        self.index = AppIndex(self.store, "user")

    def test_system_sounds_are_always_offered(self):
        g = audio.group_sessions([])
        self.assertEqual(list(g), ["system"])
        self.assertEqual((g["system"].pids, g["system"].active, g["system"].muted), ([], False, False))

    def test_groups_by_app_exe_and_system(self):
        g = audio.group_sessions([
            sess(10, r"C:\P\player.exe", aumid="Vendor.Player_x!App"),
            sess(11, r"C:\P\player.exe", state=0, mute=True, volume=40, aumid="Vendor.Player_x!App"),
            sess(20, r"C:\Tools\Beep.exe", state=0),
            sess(99, system=True, state=0),
            sess(30, r"C:\Old\gone.exe", state=2),          # expired
        ], self.index, self.store.apps)
        self.assertEqual(set(g), {"system", "app:player-abc123", "exe:beep.exe"})
        p = g["app:player-abc123"]
        self.assertEqual((p.name, p.app_id, p.icon, p.pids), ("Player", "winlink-player-abc123", "/i/p.png", [10, 11]))
        self.assertTrue(p.active)
        self.assertEqual((p.muted, p.volume), (False, 100))     # muted only if every session is
        self.assertEqual((g["exe:beep.exe"].name, g["exe:beep.exe"].app_id, g["exe:beep.exe"].active),
                         ("Beep", "", False))
        self.assertEqual(g["system"].pids, [0])                 # addressed as pid 0


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = audio.AudioStore(Path(self.tmp.name))
        self.sync = audio.AudioSync(self.store)

    def test_new_stream_adopts_the_host_state(self):
        want, push_host, pids = self.sync.step("k", (True, 100), {1: (False, 100)})
        self.assertEqual((want, push_host, pids), ((True, 100), False, [1]))
        self.assertEqual(self.store.get("k"), (True, 100))

    def test_host_change_wins_and_goes_to_windows(self):
        self.sync.step("k", (False, 100), {1: (False, 100)})
        want, push_host, pids = self.sync.step("k", (True, 60), {1: (False, 100)})
        self.assertEqual((want, push_host, pids), ((True, 60), False, [1]))

    def test_windows_change_goes_to_the_host(self):
        self.sync.step("k", (False, 100), {1: (False, 100)})
        want, push_host, pids = self.sync.step("k", (False, 100), {1: (True, 100)})
        self.assertEqual((want, push_host, pids), ((True, 100), True, []))

    def test_new_session_of_a_muted_app_is_muted_not_adopted(self):
        self.sync.step("k", (True, 100), {1: (True, 100)})
        want, push_host, pids = self.sync.step("k", (True, 100), {1: (True, 100), 2: (False, 100)})
        self.assertEqual((want, push_host, pids), ((True, 100), False, [2]))

    def test_stored_state_is_enforced_when_the_stream_comes_back(self):
        self.store.set("k", (True, 30), "App")
        self.sync.forget("k")
        want, push_host, pids = self.sync.step("k", (False, 100), {5: (False, 100)})
        self.assertEqual((want, push_host, pids), ((True, 30), True, [5]))

    def test_store_survives_reload_and_resolves_names(self):
        self.store.set("app:player-abc123", (True, 50), "Player")
        s2 = audio.AudioStore(Path(self.tmp.name))
        self.assertEqual(s2.get("app:player-abc123"), (True, 50))
        self.assertEqual(s2.resolve("player"), "app:player-abc123")
        self.assertEqual(s2.resolve("System"), "system")
        self.assertIsNone(s2.resolve("nothing"))


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.agent = FakeAgent()
        self.fake = FakeStreams()
        self.bridge = audio.AudioBridge(self.agent, audio.AudioStore(Path(self.tmp.name)),
                                        streams_factory=lambda: self.fake)

    def test_streams_follow_sessions_and_playing_state(self):
        self.agent.sessions = [sess(7, r"C:\x\game.exe", state=1)]
        self.bridge.step()
        self.assertEqual(set(self.fake.streams), {"system", "exe:game.exe"})
        self.assertFalse(self.fake.streams["exe:game.exe"]["corked"])
        self.assertTrue(self.fake.streams["system"]["corked"])
        self.agent.sessions[0]["state"] = 0
        self.bridge.step()
        self.assertTrue(self.fake.streams["exe:game.exe"]["corked"])
        self.agent.sessions = []
        self.bridge.step()
        self.assertEqual(set(self.fake.streams), {"system"})

    def test_mute_in_kde_reaches_windows_and_is_remembered(self):
        self.agent.sessions = [sess(7, r"C:\x\game.exe")]
        self.bridge.step()
        self.fake.host["exe:game.exe"] = (True, 100)            # the user clicks the speaker button
        self.bridge.step()
        self.assertEqual(self.agent.sets, [(7, True, 100)])
        self.bridge.step()
        self.assertEqual(len(self.agent.sets), 1)               # settled
        # the app stops and starts again with a fresh, unmuted session and stream
        self.agent.sessions = []
        self.bridge.step()
        self.agent.sessions = [sess(8, r"C:\x\game.exe")]
        self.bridge.step()
        self.assertEqual(self.agent.sets[-1], (8, True, 100))
        self.assertEqual(self.fake.host["exe:game.exe"], (True, 100))

    def test_system_sounds_can_be_muted_before_any_plays(self):
        self.bridge.step()
        self.fake.host["system"] = (True, 100)
        self.bridge.step()
        self.assertEqual(self.agent.sets, [])                   # no session yet
        self.agent.sessions = [sess(1460, system=True, state=1)]
        self.bridge.step()
        self.assertEqual(self.agent.sets, [(0, True, 100)])

    def test_reset_closes_the_streams(self):
        self.bridge.step()
        self.bridge.reset()
        self.assertTrue(self.fake.closed)
        self.assertIsNone(self.bridge.streams)


if __name__ == "__main__":
    unittest.main()
