"""Exercise the actual concurrent supervisor with short, isolated compiler doubles."""

import os
import signal
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from prbench import builds, live, plan
from prbench.failures import Halt, RunnerFailure

RENDEZVOUS = """
set -eu
key=${PWD##*/}
[[ $CARGO_TARGET_DIR == "$PWD/target" ]]
[[ $CARGO_BUILD_JOBS == 9 ]]
echo "$key" > target/started
for i in {1..100}; do
    [[ -f ../A/target/started && -f ../B/target/started ]] && break
    sleep 0.02
done
[[ -f ../A/target/started && -f ../B/target/started ]]
"""


class Parallel(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.script = self.root / "fixture.bash"
        self.enterContext(patch.object(builds, "COMPILE", self.script))
        self.idle = self.enterContext(patch.object(live, "idle"))
        self.enterContext(patch.object(live, "thermal", return_value=0))
        lease = self.enterContext((self.root / "lease").open("x"))
        self.runner = live.Live(SimpleNamespace(refresh=None, save=Mock(), check_lock=Mock()), lease.fileno())
        self.runner.check = Mock()
        self.attempt = {}
        self.e = {"id": "fake", "build_jobs": 9, "arms": {}}
        for k in "AB":
            tree = self.root / k
            (tree / "target").mkdir(parents=True)
            self.e["arms"][k] = {
                "tree": str(tree),
                "revision": "fixture",
                "runtime": "rosetta",
                "env": {"CARGO_TARGET_DIR": str(tree / "target")},
            }

    def compile(self, text):
        self.script.write_text(RENDEZVOUS + text)
        builds.compile_pair(self.runner, self.e, self.root, self.attempt)

    def assert_reaped(self):
        self.assertEqual(set(self.attempt["compilers"]), {"A", "B"})
        for item in self.attempt["compilers"].values():
            self.idle.assert_any_call(item["pid"])
            with self.assertRaises(ProcessLookupError):
                os.kill(item["pid"], 0)

    def test_overlap_then_barrier(self):
        self.compile("echo $key > target/result\n")
        self.assert_reaped()
        for k in "AB":
            self.assertEqual((self.root / k / "target/result").read_text().strip(), k)
            self.assertEqual(self.attempt["compilers"][k]["exit"], 0)

    def test_failure_reaps_sibling_and_reports_arm(self):
        with self.assertRaisesRegex(RunnerFailure, "B compilation failed"):
            self.compile("if [[ $key == B ]]; then exit 42; fi\nexec sleep 15")
        self.assert_reaped()
        self.runner.q.save.assert_called_with("fake", "building", "B")
        self.assertEqual(self.runner.last["exit"], 42)
        self.assertEqual(self.attempt["compilers"]["A"]["exit"], -signal.SIGTERM)

    def test_lost_lease_and_interrupt_reap_both(self):
        self.runner.q.check_lock.side_effect = [None, Halt("lost lease")]
        with self.assertRaisesRegex(Halt, "lost lease"):
            self.compile("exec sleep 15")
        self.assert_reaped()

    def test_interruption(self):
        self.runner.q.save.side_effect = lambda *_: setattr(self.runner, "stopped", True)
        with self.assertRaises(KeyboardInterrupt):
            self.compile("exec sleep 15")
        self.assert_reaped()

    def test_surviving_compiler_child_blocks_launch(self):
        self.idle.side_effect = [None, Halt("process group survived")]
        with self.assertRaisesRegex(Halt, "survived"):
            self.compile("exit 0")

    def test_disk_fault_wins_over_ordinary_exit(self):
        with self.assertRaisesRegex(Halt, "no space left"):
            self.compile("echo no space left on device; exit 1")

    def test_foreign_target(self):
        self.e["arms"]["B"]["env"] = self.e["arms"]["A"]["env"]
        with self.assertRaisesRegex(Halt, "unsafe"):
            self.compile("exit 0")
        self.runner.q.save.assert_not_called()

    def test_unverified_helper_cannot_replace_local_binary(self):
        arm = self.e["arms"]["A"]
        target = self.root / "A/target"
        binary = target / "native-src/target/release/winmac"
        binary.parent.mkdir(parents=True)
        binary.symlink_to("/bin/sh")
        with self.assertRaisesRegex(Halt, "foreign"):
            builds.install_helper(arm)
        binary.unlink()
        binary.write_text("compiled")
        binary.chmod(0o700)
        with self.assertRaisesRegex(Halt, "architecture"):
            builds.install_helper(arm)
        dest = target / "release/winmac"
        dest.parent.mkdir()
        dest.write_text("other")
        with self.assertRaisesRegex(Halt, "foreign"):
            builds.install_helper(arm)
        self.assertEqual(dest.read_text(), "other")

    def test_unsupported_checkout_or_host_keeps_launcher(self):
        host = {"ram": 64 * 2**30, "logical_cpus": 16}
        self.assertIsNone(plan.build_jobs(self.e, host))
        for arm in self.e["arms"].values():
            arm["compiler_input"] = "fixture"
        self.assertEqual(plan.build_jobs(self.e, host), 4)
        self.assertIsNone(plan.build_jobs(self.e, host | {"ram": 16 * 2**30}))
