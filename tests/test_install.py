"""Clean-room packaging check with an isolated uv tool directory."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class Packaging(unittest.TestCase):
    def test_clean_tool_install(self):
        project = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV")}
            env.update(UV_TOOL_DIR=str(root / "tools"), UV_TOOL_BIN_DIR=str(root / "bin"))
            subprocess.run(
                ["uv", "tool", "install", "--python", sys.executable, "."],
                check=True,
                cwd=project,
                env=env,
                timeout=120,
            )
            command = root / "bin/winmac-pr-bench"
            helpers = list((root / "tools").glob("*/lib/python*/site-packages/prbench/helpers/winmac"))
            self.assertEqual(len(helpers), 1)
            for name in (
                "compile.bash",
                "build-probe.bash",
                "probe.m",
                "probe.c",
                "COPYING",
                "NOTICE",
                "UPSTREAM-NOTICE",
            ):
                self.assertTrue((helpers[0] / name).is_file())
            self.assertTrue((helpers[0].parents[1] / "prewarm.bash").is_file())
            env["WINMAC_PR_BENCH_CONFIG"] = str(project / "config.yaml.example")
            for example in (project / "examples").glob("*.yaml"):
                result = subprocess.check_output([command, "validate", example], cwd=root, env=env, text=True)
                self.assertIn("Valid configuration", result)
            subprocess.run(
                ["uv", "tool", "uninstall", "winmac-pr-bench"], check=True, cwd=root, env=env, timeout=30
            )
            self.assertFalse(command.exists())
