"""Offline runner integration. Use a synthetic checkout and no game or compiler."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from prbench import live, plan
from prbench.config import load


class Prewarm(unittest.TestCase):
    def test_limits(self):
        host = {"logical_cpus": 18, "ram": 48 * 2**30}
        self.assertEqual(plan.prewarm_jobs("auto", host), {"only": 18, "recent": 1})
        self.assertEqual(plan.prewarm_jobs("auto", host | {"ram": 16 * 2**30}), {"only": 8, "recent": 1})
        self.assertEqual(plan.prewarm_jobs(4, host), {"only": 4, "recent": 1})
        with self.assertRaisesRegex(ValueError, "logical CPUs"):
            plan.prewarm_jobs(19, host)
        for value in ("true", "0", "-1", "1.5", '"2"', "null", "automatic"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "shader_jobs"):
                load(f"version: 1\ndefaults: {{shader_jobs: {value}}}\nexperiments: [{{pr: 1}}]")
        with self.assertRaisesRegex(ValueError, "unsafe"):
            load(
                'version: 1\nexperiments: [{id: example, baseline: {revision: main}, candidate: {revision: main, env: {WINMAC_PREWARM_JOBS: "8"}}}]'
            )

    def test_stock_offline_dispatch(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        tree = root / "synthetic checkout"
        dest = root / "output"
        cache = root / "cache"
        dest.mkdir()
        script = tree / "tools/macos/repro-native.sh"
        script.parent.mkdir(parents=True)
        script.write_text("""set -eu
test -z "${BASH_ENV:-}${PRBENCH_TREE:-}${PRBENCH_SHADER_JOBS:-}${PRBENCH_HOOK:-}"
echo 'containers   3 in 1.0 s: 2 already cached, 1 translated, 0 refused'
printf 'fixture %s %s\\n' "$WINMAC_PREWARM" "$WINMAC_PREWARM_JOBS"
""")
        cache.mkdir()
        (cache / "synthetic.metallib").touch()
        jobs = {"only": 18, "recent": 1}
        arm = {"tree": str(tree), "env": {"WINMAC_PREWARM_JOBS": "1"}}
        env = live.process_env(arm, jobs)
        for mode in jobs:
            with (dest / f"prewarm-{mode}.log").open("x") as log:
                subprocess.run(
                    ["bash", script],
                    cwd=tree,
                    env=env | {"WINMAC_PREWARM": mode},
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=True,
                )
        record = {}
        live.verify_prewarm(dest, record, jobs)
        self.assertEqual(record["prewarm_jobs"], jobs)
        for mode, count in jobs.items():
            self.assertIn(f"fixture {mode} {count}", (dest / f"prewarm-{mode}.log").read_text())
        for cwd, mode in ((tree, "0"), (root, "only")):
            output = subprocess.check_output(
                ["bash", script], cwd=cwd, env=env | {"WINMAC_PREWARM": mode}, text=True
            )
            self.assertTrue(output.endswith(f"fixture {mode} 1\n"))
        self.assertNotIn("BASH_ENV", live.process_env(arm))
        (dest / "prewarm-recent.log").write_text("pr-bench prewarm recent jobs=18\n")
        with self.assertRaisesRegex(ValueError, "unverified recent"):
            live.verify_prewarm(dest, {}, jobs)
