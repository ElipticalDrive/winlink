"""position_shim (builds host/shim/railpos.c at runtime) and the LD_PRELOAD environment."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import testutil  # noqa: F401  (sets up sys.path)
from winlink import session


def can_build() -> bool:
    cc = shutil.which(os.environ.get("CC", "cc"))
    if not cc:
        return False
    r = subprocess.run([cc, "-E", "-x", "c", "-"], input="#include <X11/Xlib.h>\n",
                       capture_output=True, text=True)
    return r.returncode == 0


class PositionShimTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    @unittest.skipUnless(can_build(), "needs cc and X11 headers")
    def test_builds_reuses_and_rebuilds(self):
        out = session.position_shim(self.dir)
        self.assertEqual(out, str(self.dir / "railpos.so"))
        so = Path(out)
        self.assertTrue(so.is_file())
        self.assertEqual(list(self.dir.glob("*.tmp")), [])

        # Up to date: reused, no compiler run.
        with mock.patch.object(session.subprocess, "run") as run:
            self.assertEqual(session.position_shim(self.dir), out)
            run.assert_not_called()

        # Source newer than the .so: rebuilt.
        st = so.stat()
        os.utime(session.SHIM_SOURCE, None)
        os.utime(so, (st.st_atime, session.SHIM_SOURCE.stat().st_mtime - 100))
        before = so.stat().st_mtime
        self.assertEqual(session.position_shim(self.dir), out)
        self.assertGreater(so.stat().st_mtime, before)

    def test_rebuild_when_source_newer_runs_compiler(self):
        src = self.dir / "s.c"
        src.write_text("int x;\n")
        so = self.dir / "railpos.so"
        so.write_text("old")
        os.utime(so, (1000, 1000))
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            Path(cmd[cmd.index("-o") + 1]).write_text("new")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(session.subprocess, "run", fake_run):
            self.assertEqual(session.position_shim(self.dir, src), str(so))
        self.assertEqual(len(calls), 1)
        self.assertEqual(so.read_text(), "new")

    def test_build_failure_returns_none_and_warns(self):
        src = self.dir / "bad.c"
        src.write_text("this is not C\n")
        with mock.patch.dict(os.environ, {"CC": "cc"}):
            if not shutil.which("cc"):
                self.skipTest("no cc")
            with self.assertLogs(session.log, "WARNING") as logs:
                self.assertIsNone(session.position_shim(self.dir, src))
        self.assertIn("cannot build", logs.output[0])
        self.assertFalse((self.dir / "railpos.so").exists())
        self.assertEqual(list(self.dir.glob("*.tmp")), [])

    def test_missing_compiler_returns_none_and_warns(self):
        with mock.patch.dict(os.environ, {"CC": "/nonexistent/cc"}), \
                self.assertLogs(session.log, "WARNING") as logs:
            self.assertIsNone(session.position_shim(self.dir))
        self.assertIn("cannot build", logs.output[0])


class PreloadEnvironmentTest(unittest.TestCase):
    CFG = SimpleNamespace(rdp_sound=False, audio_per_app=False)

    def test_no_shim_leaves_environment_alone(self):
        self.assertIsNone(session.rdp_environment(self.CFG))
        self.assertIsNone(session.rdp_environment(self.CFG, None))

    def test_shim_is_preloaded_ahead_of_existing_value(self):
        with mock.patch.dict(os.environ, {"LD_PRELOAD": "libfoo.so"}):
            env = session.rdp_environment(self.CFG, "/x/railpos.so")
        self.assertEqual(env["LD_PRELOAD"], "/x/railpos.so libfoo.so")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LD_PRELOAD", None)
            self.assertEqual(session.rdp_environment(self.CFG, "/x/railpos.so")["LD_PRELOAD"],
                             "/x/railpos.so")

    def test_only_built_when_keep_position_is_on(self):
        # The daemon's call site: position_shim() runs only if rdp_keep_position is set.
        import inspect
        src = inspect.getsource(session)
        self.assertIn('position_shim() if opt(self.cfg, "rdp_keep_position", True) else None', src)


if __name__ == "__main__":
    unittest.main()
