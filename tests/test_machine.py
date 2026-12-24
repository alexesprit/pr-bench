"""Local settings are independent of the experiment YAML and current directory."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from prbench import paths, seeds


class MachineConfig(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.base)}, clear=True))
        self.file = paths.config_path()
        self.file.parent.mkdir(parents=True)

    def test_defaults_and_precedence(self):
        self.assertEqual(paths.load_machine(), paths.Machine())
        self.file.write_text("version: 1\npaths: {application_dir: ../../app, data_dir: ~/inputs}\n")
        self.assertEqual(paths.load_machine().data_dir, self.base / "inputs")
        self.assertEqual(paths.load_machine().application_dir, self.base / "app")
        os.environ["WINMAC_PR_BENCH_CONFIG"] = str(self.base / "missing")
        with self.assertRaisesRegex(ValueError, "does not exist"):
            paths.load_machine()
        os.environ["WINMAC_PR_BENCH_CONFIG"] = "relative"
        with self.assertRaises(ValueError):
            paths.load_machine()

    def test_invalid_config(self):
        for text in (
            "version: true",
            "title_id: 12345678",
            "title_id: ../other",
            "unknown: true",
            "paths: {unknown: x}",
            "paths: {cache_dir: a, cache_dir: b}",
            "paths: {cache_dir: 4}",
            "paths: {cache_dir: ''}",
            "paths: {application_dir: foo, cache_dir: foo/bar}",
            "paths: {application_dir: foo, runner_dir: foo}",
            "paths: {cache_dir: saves/7952987A/tmp, data_dir: saves}",
            "paths: {wine_prefix: /}",
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.file.write_text(text if text.startswith("version:") else "version: 1\n" + text)
                paths.load_machine()

    def test_title_isolates_seeds(self):
        experiment = {
            "kind": "performance",
            "profile": "series-x",
            "arms": {"A": {"runtime": "rosetta", "env": {}}},
        }
        tools = {"chip": "Apple M5 Pro", "macOS": "26.6.2"}
        default = seeds.identity(experiment, tools)
        self.assertEqual(default["title_id"], paths.DEFAULT_TITLE)
        with patch.object(paths, "machine", paths.Machine(title_id="0123ABCD")):
            self.assertEqual(seeds.identity(experiment, tools), default | {"title_id": "0123ABCD"})

    def test_search_path_excludes_working_directory(self):
        os.environ["PATH"] = "/bin:.:relative::/bin:/usr/bin"
        self.assertEqual(paths.search_path(), "/bin:/usr/bin")

    def test_machine_example(self):
        os.environ["WINMAC_PR_BENCH_CONFIG"] = str(
            Path(__file__).resolve().parents[1] / "config.yaml.example"
        )
        example = paths.load_machine()
        self.assertEqual(example.title_id, paths.DEFAULT_TITLE)
        self.assertEqual(example.runner_dir.name, "winmac-bench-macos")
