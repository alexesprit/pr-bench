"""Operator policy, preset provenance, and approval for a locked queue."""

import io
import os
import subprocess
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml

from prbench import cli, paths, plan, state
from prbench.config import profile_inputs
from prbench.revisions import git


class Configuration(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.file = self.root / "operator.yaml"
        self.experiments = self.root / "experiment.yaml"
        self.enterContext(patch.dict(os.environ, {"WINMAC_PR_BENCH_CONFIG": str(self.file)}))
        self.enterContext(patch("prbench.paths.lease_path", return_value=self.root / "execution.lock"))
        self.policy = {
            "version": 1,
            "paths": {
                "application_dir": "app",
                "cache_dir": "caches",
                "data_dir": "title",
                "wine": "/usr/bin/false",
            },
            "defaults": {
                "profile": "m5-pro",
                "runtime": "rosetta",
                "track": "./route.toml",
                "cooldown_seconds": 42,
                "retries": {"cold": 1},
                "gpu_recovery": {"cooldown_seconds": 180},
                "cache": {"mode": "cold"},
                "cleanup": {"worktrees": False},
            },
            "profiles": {
                "m5-pro": {
                    "extends": "series-x",
                    "env": {"WINMAC_METAL_MTL4_COMPILER": "1", "WINMAC_FRAME_RATE": "90"},
                }
            },
        }
        self.row = {"id": "demo", "baseline": {"revision": "main"}, "candidate": {"revision": "feature"}}
        self.write()

    def write(self, **queue):
        self.file.write_text(yaml.safe_dump(self.policy))
        self.experiments.write_text(yaml.safe_dump({"version": 1, "experiments": [self.row], **queue}))

    def rows(self):
        return paths.load_machine().experiments(self.experiments)

    def invoke(self, *command, tty=False, answer="no"):
        stdout, stderr = io.StringIO(), io.StringIO()
        response = {"side_effect": answer} if isinstance(answer, BaseException) else {"return_value": answer}
        with (
            patch("sys.argv", ["winmac-pr-bench", *map(str, command)]),
            patch("sys.stdin.isatty", return_value=tty),
            patch("builtins.input", **response) as prompt,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = cli.main()
        return code, stdout.getvalue() + stderr.getvalue(), prompt.call_count

    def test_minimal_yaml_and_resolution(self):
        (row,) = self.rows()
        self.assertEqual(
            (row["profile"], row["track"], row["cooldown_seconds"]),
            ("m5-pro", str(self.root / "route.toml"), 42),
        )
        self.assertEqual(row["retries"]["cold"], 1)
        self.assertEqual(row["gpu_recovery"]["cooldown_seconds"], 180)
        self.assertEqual(row["cache"]["mode"], "cold")
        self.assertFalse(row["cleanup"]["worktrees"])
        self.assertFalse(row["configuration"]["deviations"])
        self.assertEqual(row["arms"]["A"]["setting_sources"]["WINMAC_METAL4_CMD"], "built-in series-x")
        self.assertEqual(row["arms"]["A"]["setting_sources"]["WINMAC_METAL_MTL4_COMPILER"], "local profile")
        self.assertEqual(self.invoke("validate", self.experiments)[0], 0)

    def test_precedence_deviations_and_implicit_size(self):
        self.policy["defaults"]["env"] = {"WINMAC_METAL_MTL4_COMPILER": "1"}
        self.row["env"] = {"WINMAC_FRAME_RATE": "80", "WINMAC_OUTPUT": "1920x1080"}
        self.row["candidate"]["env"] = {"WINMAC_METAL4_CMD": "0", "WINMAC_THREAD_ORDER": "1"}
        self.write(defaults={"env": {"WINMAC_METAL_MTL4_COMPILER": "0", "WINMAC_FRAME_RATE": "60"}})
        (row,) = self.rows()
        actual = profile_inputs(row, {"overrides": row["arms"]["B"]["env"]})
        self.assertEqual(actual["WINMAC_FRAME_RATE"], "80")
        self.assertEqual(actual["WINMAC_METAL_MTL4_COMPILER"], "0")
        self.assertNotIn("WINMAC_RENDER_SIZE", actual)
        changes = {(x["scope"], x["setting"]): x["source"] for x in row["configuration"]["deviations"]}
        self.assertEqual(changes["demo/baseline", "WINMAC_METAL_MTL4_COMPILER"], "queue defaults")
        self.assertEqual(changes["demo/candidate", "WINMAC_FRAME_RATE"], "experiment")
        self.assertEqual(changes["demo/candidate", "WINMAC_METAL4_CMD"], "candidate")
        self.assertIn("implicit", changes["demo/candidate", "WINMAC_RENDER_SIZE"])
        self.assertNotIn(("demo/candidate", "WINMAC_THREAD_ORDER"), changes)
        self.write(profiles={"m5-pro": {"extends": "series-x", "env": {"WINMAC_METAL_MTL4_COMPILER": "0"}}})
        self.assertIn(
            "profile definition", {x["setting"] for x in self.rows()[0]["configuration"]["deviations"]}
        )

    def test_fully_merged_validation(self):
        self.policy["defaults"]["pipeline_quiet_seconds"] = 60
        self.write(defaults={"pipeline_timeout_seconds": 20})
        code, message, _ = self.invoke("validate", self.experiments)
        self.assertEqual(code, 2)
        self.assertIn("must exceed", message)

    def test_display_sync_threshold_and_drawable(self):
        self.row["candidate"]["env"] = {"WINMAC_METAL_DISPLAY_SYNC": "0"}
        self.write(defaults={"threshold_percent": 3})
        keys = {x["setting"] for x in self.rows()[0]["configuration"]["deviations"]}
        self.assertEqual(keys, {"threshold_percent", "WINMAC_METAL_DISPLAY_SYNC"})
        self.row["drawable"] = "2560x1440"
        self.row["candidate"]["env"]["WINMAC_METAL_DRAWABLE"] = "1920x1080"
        self.write()
        self.assertIn("forced drawable conflicts", self.invoke("validate", self.experiments)[1])
        self.assertIn("forced drawable conflicts", self.invoke("doctor", self.experiments)[1])

    def test_equivalent_alias_shadow(self):
        self.policy["profiles"]["m5-pro"] = {"extends": "series-x", "fg": False}
        self.write(profiles={"m5-pro": {"extends": "series-x", "env": {"WINMAC_METALFX_FG": "0"}}})
        self.assertFalse(self.rows()[0]["configuration"]["deviations"])

    def test_doctor_warns_without_approval(self):
        (self.root / "title/7952987A").mkdir(parents=True)
        self.write(defaults={"env": {"WINMAC_METAL_MTL4_COMPILER": "0"}})
        with patch("prbench.cli.prerequisites"), patch("prbench.cli.doctor_rust"):
            code, message, prompts = self.invoke("doctor", self.experiments)
        self.assertEqual((code, prompts), (0, 0))
        self.assertIn('expected "1" · requested "0" · source queue defaults', message)

    def test_approval_lifecycle(self):
        def fake_plan(rows, folder):
            return {
                "version": 1,
                "queue": folder.name,
                "folder": str(folder),
                "machine": paths.machine.snapshot(),
                "experiments": rows,
            }

        self.write(defaults={"env": {"WINMAC_METAL_MTL4_COMPILER": "0"}})
        with (
            patch("prbench.state.plan", side_effect=fake_plan),
            patch("prbench.execute.experiment") as run,
            patch("prbench.execute.Live.check"),
            patch("prbench.execute.session", return_value=nullcontext()),
            patch("prbench.execute.display", return_value=nullcontext()),
            patch("prbench.execute.report"),
            patch.object(state.Queue, "status"),
        ):
            self.assertEqual(self.invoke("run", self.experiments)[0], 2)
            self.assertEqual(self.invoke("run", self.experiments, tty=True)[::2], (2, 1))
            self.assertEqual(self.invoke("run", self.experiments, tty=True, answer=EOFError())[0], 2)
            self.assertEqual(
                self.invoke("run", self.experiments, tty=True, answer=KeyboardInterrupt())[0], 130
            )
            self.assertIn("unknown experiment", self.invoke("retry", "typo", "--accept-deviations")[1])
            self.assertIn("unknown experiment", self.invoke("recover", "typo", "--accept-deviations")[1])
            self.assertEqual(self.invoke("resume")[0], 2)
            run.assert_not_called()
            self.assertEqual(self.invoke("run", self.experiments, tty=True, answer="yes")[::2], (0, 1))
            with patch.object(paths, "machine", paths.load_machine()):
                first = state.Queue(readonly=True)
                self.assertTrue(first.deviations_accepted)
                locked = (first.folder / "plan.lock.json").read_bytes()
            self.policy["defaults"]["cooldown_seconds"] = 45
            self.write(defaults={"env": {"WINMAC_METAL_MTL4_COMPILER": "0"}})
            self.assertEqual(self.invoke("resume")[::2], (0, 0))
            self.assertEqual((first.folder / "plan.lock.json").read_bytes(), locked)
            self.assertEqual(self.invoke("run", self.experiments)[0], 2)
            with patch.object(paths, "machine", paths.load_machine()):
                second = state.Queue(readonly=True)
                self.assertNotEqual(first.lock_sha, second.lock_sha)
                self.assertFalse(second.deviations_accepted)
                (second.folder / "configuration-accepted").write_text(first.lock_sha)
            self.assertEqual(self.invoke("resume")[0], 2)
            with patch("prbench.execute.session", side_effect=OSError("session startup failed")):
                code, message, prompts = self.invoke("resume", "--accept-deviations")
            self.assertEqual((code, prompts), (2, 0))
            self.assertIn("session startup failed", message)
            self.assertTrue(second.deviations_accepted)
            run.side_effect = KeyboardInterrupt
            self.assertEqual(self.invoke("resume")[::2], (130, 0))
            run.side_effect = None
            self.assertEqual(self.invoke("resume")[::2], (0, 0))
            self.write()
            self.assertEqual(self.invoke("run", self.experiments, tty=True)[::2], (0, 0))

    def preset_revisions(self, *contents):
        repo = self.root / "repo"
        git(self.root, "init", "-q", str(repo))
        path = repo / "tools/macos/sets/test.txt"
        path.parent.mkdir(parents=True)
        commits = []
        for flags in contents:
            path.write_text(flags)
            git(repo, "add", ".")
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "commit",
                    "-qm",
                    "Set preset",
                ],
                check=True,
            )
            commits.append(git(repo, "rev-parse", "HEAD"))
        return repo, path, commits

    def test_revision_local_preset_drift(self):
        repo, path, commits = self.preset_revisions("WINMAC_METAL4_CMD=1\n", "WINMAC_METAL4_CMD=0\n")
        self.policy["profiles"]["m5-pro"]["env"]["WINMAC_SET"] = "test"
        self.write()
        (row,) = self.rows()
        changes = plan.inspect_presets(row, dict(zip("AB", ((repo, rev) for rev in commits), strict=True)))
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["source"], "candidate revision")
        self.assertEqual(row["arms"]["B"]["preset"]["sha256"], plan.digest(path))
        self.assertNotEqual(row["arms"]["A"]["preset"]["sha256"], row["arms"]["B"]["preset"]["sha256"])
        self.policy["profiles"]["m5-pro"]["env"]["WINMAC_SET"] = "other"
        self.policy["profiles"]["m5-pro"]["preset_sha256"] = "1" * 64
        self.write(
            defaults={"profile": "alternate"},
            profiles={
                "alternate": {"extends": "series-x", "env": {"WINMAC_SET": "test"}, "preset_sha256": "2" * 64}
            },
        )
        (row,) = self.rows()
        changes = plan.inspect_presets(row, {"A": (repo, commits[1]), "B": (repo, commits[1])})
        self.assertEqual(
            [x["expected"] for x in changes if x["setting"] == "preset SHA-256"], ["2" * 64, "2" * 64]
        )

    def test_preset_resolution_enforces_ownership_and_constraints(self):
        entries = {
            "WINMAC_PACE_32=1": "unsafe or diagnostic key",
            "WINMAC_METAL_DLL=/tmp/other.dll": "unsafe or diagnostic key",
            "WINMAC_CONFIG=/tmp/other.toml": "unsafe or diagnostic key",
            "WINEPREFIX=/tmp/other-prefix": "unsafe or diagnostic key",
            "WINMAC_RAY_QUERIES=1": "ray query selection requires hardware rays",
            "WINMAC_METAL_DRAWABLE=1920x1080": "forced drawable conflicts",
        }
        repo, _, commits = self.preset_revisions(*(line + "\n" for line in entries))
        self.row.update(
            repository=str(repo),
            profile="explicit",
            env={"WINMAC_SET": "test", "RAYS": "0"},
            drawable="2560x1440",
        )
        for commit, (line, error) in zip(commits, entries.items(), strict=True):
            with self.subTest(line=line):
                self.row["baseline"]["revision"] = self.row["candidate"]["revision"] = commit
                self.write()
                with patch("prbench.plan.prerequisites", return_value={}):
                    for command in ("validate", "doctor", "plan"):
                        code, message, _ = self.invoke(command, self.experiments)
                        self.assertEqual(code, 2, message)
                        self.assertIn(error, message)

    def test_frame_clock_deviation_from_arm_or_preset(self):
        self.row["candidate"]["env"] = {"WINMAC_FRAME_HZ": "30"}
        self.write()
        (row,) = self.rows()
        changes = row["configuration"]["deviations"]
        self.assertEqual([(d["setting"], d["source"]) for d in changes], [("WINMAC_FRAME_HZ", "candidate")])
        repo, _, (commit,) = self.preset_revisions("WINMAC_FRAME_HZ=30\n")
        self.row["candidate"]["env"] = {"WINMAC_SET": "test"}
        self.write()
        (row,) = self.rows()
        changes = plan.inspect_presets(row, {"B": (repo, commit)})
        clock = next(d for d in changes if d["setting"] == "WINMAC_FRAME_HZ")
        self.assertEqual(clock["source"], f"{commit}:tools/macos/sets/test.txt")
        self.assertEqual(clock["requested"], "30")
