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


HINTS_PROBE = r"""
#include <stdio.h>
#include <X11/Xlib.h>
#include <X11/Xutil.h>

/* Stands in for libX11's: the shim reaches it through dlsym(RTLD_NEXT). */
void XSetWMNormalHints(Display *dpy, Window w, XSizeHints *h)
{
	(void)dpy; (void)w;
	printf("%d %d %d %d %d\n", !!(h->flags & PPosition), !!(h->flags & PMinSize),
	       !!(h->flags & PMaxSize), h->min_width, h->min_height);
}
"""

HINTS_MAIN = r"""
#include <X11/Xlib.h>
#include <X11/Xutil.h>

int main(void)
{
	XSizeHints h = { 0 };

	h.flags = PMinSize | PMaxSize;
	h.min_width = h.max_width = 122;
	h.min_height = h.max_height = 80;
	XSetWMNormalHints(NULL, 0, &h);
	return 0;
}
"""


@unittest.skipUnless(can_build(), "needs cc and X11 headers")
class ShimSizeHintsTest(unittest.TestCase):
    """The built shim, preloaded into a program whose XSetWMNormalHints is a stub."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        d = Path(tmp.name)
        cc = os.environ.get("CC", "cc")
        (d / "fake.c").write_text(HINTS_PROBE)
        (d / "main.c").write_text(HINTS_MAIN)
        subprocess.run([cc, "-shared", "-fPIC", "-o", str(d / "libfakex.so"), str(d / "fake.c")],
                       check=True, capture_output=True)
        subprocess.run([cc, "-o", str(d / "main"), str(d / "main.c"), f"-L{d}", "-lfakex",
                        f"-Wl,-rpath,{d}"], check=True, capture_output=True)
        cls.main = str(d / "main")
        cls.shim = session.position_shim(d)

    def hints(self, value=None):
        env = {k: v for k, v in os.environ.items()
               if k not in ("LD_PRELOAD", session.SHIM_KEEP_MIN_SIZE)}
        env["LD_PRELOAD"] = self.shim
        if value is not None:
            env[session.SHIM_KEEP_MIN_SIZE] = value
        out = subprocess.run([self.main], env=env, check=True, capture_output=True, text=True).stdout
        return [int(x) for x in out.split()]

    def test_minimum_size_is_dropped_by_default(self):
        # position flag, PMinSize, PMaxSize, min_width, min_height
        for value in (None, "", "0"):
            self.assertEqual(self.hints(value), [1, 0, 1, 0, 0], value)

    def test_minimum_size_is_kept_on_request(self):
        self.assertEqual(self.hints("1"), [1, 1, 1, 122, 80])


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

    def test_keep_min_size_only_for_the_patched_client(self):
        state = Path("/nonexistent/state")
        built = str(session.built_rdp_binary(state))
        cfg = testutil.fake_cfg()
        self.assertTrue(session.keep_min_size(cfg, built, state))
        self.assertFalse(session.keep_min_size(cfg, "xfreerdp", state))
        self.assertFalse(session.keep_min_size(cfg, "/opt/x/bin/xfreerdp", state))
        # The escape hatch, as a TOML boolean or a string, from the dataclass or _extra.
        for on, off in ((True, False), ("true", "false"), ("1", "0")):
            self.assertTrue(session.keep_min_size(
                testutil.fake_cfg(rdp_keep_min_size=on), "/opt/x/bin/xfreerdp", state))
            self.assertFalse(session.keep_min_size(
                testutil.fake_cfg(_extra={"rdp_keep_min_size": off}), built, state))
        for auto in ("auto", "", "nonsense"):
            c = testutil.fake_cfg(rdp_keep_min_size=auto)
            self.assertTrue(session.keep_min_size(c, built, state))
            self.assertFalse(session.keep_min_size(c, "xfreerdp", state))

    def test_keep_min_size_reaches_the_shim_only(self):
        var = session.SHIM_KEEP_MIN_SIZE
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(var, None)
            self.assertEqual(session.rdp_environment(self.CFG, "/x/railpos.so", True)[var], "1")
            self.assertNotIn(var, session.rdp_environment(self.CFG, "/x/railpos.so", False))
            self.assertNotIn(var, session.rdp_environment(self.CFG, "/x/railpos.so"))
            # No shim, nothing else to set: still "environment unchanged".
            self.assertIsNone(session.rdp_environment(self.CFG, None, True))
            # No shim but another reason for an environment: the variable stays out.
            sound = SimpleNamespace(rdp_sound=True, audio_per_app=True)
            self.assertNotIn(var, session.rdp_environment(sound, None, True))
        # A value inherited from the daemon's environment does not reach a stock client.
        with mock.patch.dict(os.environ, {var: "1"}):
            self.assertNotIn(var, session.rdp_environment(self.CFG, "/x/railpos.so", False))

    def test_start_rdp_passes_keep_min_size_for_its_binary(self):
        import inspect
        self.assertIn("keep_min_size(self.cfg, binary, self.state_dir)",
                      inspect.getsource(session.Daemon._start_rdp))

    def test_only_built_when_keep_position_is_on(self):
        # The daemon's call site: position_shim() runs only if rdp_keep_position is set.
        import inspect
        src = inspect.getsource(session)
        self.assertIn('position_shim() if opt(self.cfg, "rdp_keep_position", True) else None', src)


if __name__ == "__main__":
    unittest.main()
