"""Which xfreerdp is run (session.resolve_rdp_binary) and `winlink build-freerdp`."""

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import testutil  # noqa: F401  (sets up sys.path)
from winlink import cli, config, session, vm


def make_built(state_dir: Path, executable: bool = True) -> Path:
    exe = state_dir / "freerdp" / "bin" / "xfreerdp"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755 if executable else 0o644)
    return exe


class ResolveRdpBinaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_auto_without_build_is_path_xfreerdp(self):
        self.assertEqual(session.resolve_rdp_binary(testutil.fake_cfg(), self.state), "xfreerdp")

    def test_auto_uses_the_build(self):
        exe = make_built(self.state)
        got = session.resolve_rdp_binary(testutil.fake_cfg(rdp_binary=""), self.state)
        self.assertEqual(got, str(exe))
        self.assertTrue(session.is_built_rdp_binary(got, self.state))
        self.assertFalse(session.is_built_rdp_binary("xfreerdp", self.state))

    def test_build_is_picked_up_without_restart(self):
        cfg = testutil.fake_cfg()
        self.assertEqual(session.resolve_rdp_binary(cfg, self.state), "xfreerdp")
        exe = make_built(self.state)
        self.assertEqual(session.resolve_rdp_binary(cfg, self.state), str(exe))

    def test_non_executable_file_is_ignored(self):
        make_built(self.state, executable=False)
        self.assertEqual(session.resolve_rdp_binary(testutil.fake_cfg(), self.state), "xfreerdp")

    def test_directory_is_ignored(self):
        (self.state / "freerdp" / "bin" / "xfreerdp").mkdir(parents=True)
        self.assertEqual(session.resolve_rdp_binary(testutil.fake_cfg(), self.state), "xfreerdp")

    def test_explicit_value_wins_over_the_build(self):
        make_built(self.state)
        self.assertEqual(session.resolve_rdp_binary(testutil.fake_cfg(rdp_binary="xfreerdp"), self.state),
                         "xfreerdp")
        self.assertEqual(session.resolve_rdp_binary(testutil.fake_cfg(rdp_binary="/opt/x/xfreerdp3"), self.state),
                         "/opt/x/xfreerdp3")
        # a key the dataclass does not know yet (older config object)
        self.assertEqual(session.resolve_rdp_binary(testutil.fake_cfg(_extra={"rdp_binary": "/o/x"}), self.state),
                         "/o/x")

    def test_default_state_dir_is_the_config_one(self):
        self.assertEqual(session.built_rdp_binary(), config.STATE_DIR / "freerdp" / "bin" / "xfreerdp")

    def test_config_default_is_auto(self):
        self.assertEqual(config.Config().rdp_binary, "")

    def test_vm_helper_prefers_the_build(self):
        exe = make_built(self.state)
        with mock.patch.object(session, "paths", lambda: (self.state, self.state)):
            self.assertEqual(vm.freerdp_binary(testutil.fake_cfg()), str(exe))
            self.assertEqual(vm.freerdp_binary(), str(exe))
            with mock.patch.object(vm.shutil, "which", lambda name: f"/usr/bin/{name}"):
                self.assertEqual(vm.freerdp_binary(testutil.fake_cfg(rdp_binary="xfreerdp")),
                                 "/usr/bin/xfreerdp3")


class BuildFreerdpCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(config, "REPO_DIR", self.repo)
        p.start()
        self.addCleanup(p.stop)

    def add_script(self) -> Path:
        script = self.repo / "host" / "freerdp" / "build.sh"
        script.parent.mkdir(parents=True)
        script.write_text("#!/bin/sh\n")
        return script

    def run_cli(self, argv, returncode=0):
        out, err = io.StringIO(), io.StringIO()
        done = SimpleNamespace(returncode=returncode)
        with mock.patch.object(cli.subprocess, "run", return_value=done) as run, \
                mock.patch.object(cli.shutil, "which", return_value=None), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv)
        return rc, run, out.getvalue(), err.getvalue()

    def test_runs_the_script_and_says_how_to_switch(self):
        script = self.add_script()
        rc, run, out, _ = self.run_cli(["build-freerdp"])
        self.assertEqual(rc, 0)
        run.assert_called_once_with(["bash", str(script)])   # no capture: output is streamed
        self.assertIn("winlink daemon --stop", out)
        self.assertIn("next connect", out)

    def test_prefix_is_passed_through(self):
        script = self.add_script()
        rc, run, out, _ = self.run_cli(["build-freerdp", "--prefix", "/opt/frdp"])
        self.assertEqual(rc, 0)
        run.assert_called_once_with(["bash", str(script), "--prefix", "/opt/frdp"])
        self.assertIn('rdp_binary = "/opt/frdp/bin/xfreerdp"', out)

    def test_exit_code_of_a_failed_build_is_returned(self):
        self.add_script()
        rc, _, out, err = self.run_cli(["build-freerdp"], returncode=3)
        self.assertEqual(rc, 3)
        self.assertNotIn("next connect", out)
        self.assertIn("failed", err)

    def test_missing_script(self):
        rc, run, _, err = self.run_cli(["build-freerdp"])
        self.assertEqual(rc, 1)
        run.assert_not_called()
        self.assertIn("build.sh", err)
        self.assertIn("not found", err)


if __name__ == "__main__":
    unittest.main()
