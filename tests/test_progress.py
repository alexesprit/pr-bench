"""Read-only progress against an isolated SQLite journal and synthetic logs."""

import contextlib
import io
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from rich.console import Console

from prbench import cli, paths, progress, state


class Progress(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(root), TERM="xterm", clear=True))
        root = paths.support_dir()
        self.enterContext(patch.object(paths, "machine", paths.Machine(application_dir=root)))
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(
            patch(
                "prbench.state.plan",
                side_effect=lambda rows, folder: {
                    "version": 1,
                    "queue": folder.name,
                    "folder": str(folder),
                    "experiments": rows,
                },
            )
        )
        self.key = "pr-586"
        self.row = {
            "id": self.key,
            "track": "downtown",
            "duration": "60s",
            "cooldown_seconds": 35,
            "order": ["A1", "B1", "B2", "A2"],
            "arms": {k: {"runtime": "rosetta", "env": {}} for k in "AB"},
        }
        self.q = state.create([self.row])
        self.raw = self.q.folder / "raw/pr-586/1"
        self.raw.mkdir(parents=True)
        self.job = self.q.jobs[self.key]
        self.attempt = {"start": 100, "raw": str(self.raw), "builds": {}, "runs": []}
        self.job["attempts"].append(self.attempt)
        with patch("time.time", return_value=105):
            self.q.save(self.key, "building", "A")

    def test_clocks_log_age_and_transition(self):
        log = self.raw / "A-build.log"
        log.touch()
        os.utime(log, (108, 108))
        with patch("time.time", return_value=110):
            self.q.save(self.key, "building", "A")
            frame = progress.Frame(state.Queue(readonly=True))
        self.assertIn("Stage elapsed  00:00:05", frame.render(110).plain)
        latest = frame.render(111).plain
        self.assertIn("Stage elapsed  00:00:06", latest)
        self.assertIn("Experiment elapsed  00:00:11", latest)
        self.assertIn("Queue elapsed  00:00:11", latest)
        self.assertIn("A-build.log  ·  updated 00:00:03 ago", latest)
        log.unlink()
        self.assertNotIn("A-build.log", frame.render(112).plain)
        with patch("time.time", return_value=113):
            self.q.save(self.key, "building", "B")
            self.assertIn("Stage elapsed  00:00:01", progress.Frame(self.q).render(114).plain)

    def test_pipeline_activity(self):
        dest = self.raw / "A-prep1"
        dest.mkdir()
        dest.with_suffix(".log").write_text(
            "[1970-01-01T00:02:30Z] [measured] event=pipeline_wait name=after hour=-1\n"
        )
        (dest / "winmac.log").write_text("pace32 tick frame=72 ns=40000 ok=1 pipes=4 pending=80\n")
        lines = progress.activity(self.raw, "warming", dest.name, {"path": str(dest)}, 153)
        self.assertIn("Waiting after flight · 4 pipelines pending 00:00:03", lines[-1])

    def test_prewarm_cooldown_and_scored_retry(self):
        dest = self.raw / "A-prep1"
        dest.mkdir()
        (dest / "prewarm-only.log").write_text(
            "26494 of 26503 containers (99%), 12 s; all files so far: 26000 cached, 8 translated, 1 refused\n"
        )
        self.attempt["runs"].append({"label": dest.name, "path": str(dest)})
        with patch("time.time", return_value=110):
            self.q.save(self.key, "warming", dest.name, cooldown=35)
            frame = progress.Frame(self.q)
        self.assertIn("Cooldown  00:00:34 left", frame.render(111.5).plain)
        self.assertIn("26494 / 26503 containers", frame.render(146).plain)
        self.assertIn("26000 cached · 8 newly translated", frame.render(146).plain)
        self.attempt["runs"][0]["valid"] = True
        self.attempt["failures"] = [
            {
                "arm": "B1",
                "classification": "retryable",
                "phase": "measuring",
                "reason": "Camera",
                "decision": "restart",
                "retries": 1,
            }
        ]
        self.attempt["runs"] += [
            {"label": "B1", "valid": True, "superseded": True},
            {"label": "A1", "valid": True},
            {"label": "B1", "path": str(self.raw / "B1-retry1")},
        ]
        (self.raw / "B1-retry1.log").write_text(
            "[1970-01-01T00:02:30Z] [measured] event=phase name=flight hour=12\n"
        )
        with patch("time.time", return_value=150):
            self.q.save(self.key, "measuring", "B1")
            text = progress.Frame(self.q).render(153).plain
        for item in (
            "✓ Warm A",
            "✓ A1 → ● B1 → ○ B2 → ○ A2",
            "Measure B1 (2/4)",
            "flight 00:00:03",
            "Camera · retries 1",
        ):
            self.assertIn(item, text)

    def test_terminal_ticks_without_database_writes(self):
        stream = io.StringIO()
        before = self.q.db.total_changes
        self.job["stage_since"] = time.time()
        with (
            patch(
                "prbench.progress.Console", return_value=Console(file=stream, force_terminal=True, width=110)
            ),
            progress.display(self.q) as live,
        ):
            self.assertIsNotNone(live)
            threading.Event().wait(1.25)
            self.assertIn("Stage elapsed  00:00:01", stream.getvalue())
        self.assertIsNone(self.q.refresh)
        self.assertEqual(self.q.db.total_changes, before)

    def test_watcher_follows_selected_queue_read_only(self):
        reader = state.Queue(readonly=True)
        self.assertEqual(reader.jobs[self.key]["stage_since"], 105)
        with self.assertRaises(sqlite3.OperationalError):
            reader.db.execute("DELETE FROM jobs")

        def advance(delay):
            self.assertEqual(delay, 1)
            self.assertEqual(wait.call_count, 1)
            state.create([self.row])
            self.attempt["end"] = 115
            self.q.save(self.key, "interrupted")

        with (
            patch("prbench.progress.Console", return_value=Console(force_terminal=False)),
            patch("time.sleep", side_effect=advance) as wait,
        ):
            progress.watch(reader)
        wait.assert_called_once()
        self.assertIn("Interrupted", self.output.getvalue())
        self.assertNotIn("\033", self.output.getvalue())
        self.assertEqual(reader.folder, self.q.folder)
        self.assertEqual(reader.db.total_changes, 0)

    def test_ctrl_c_only_stops_watcher(self):
        with (
            patch("prbench.paths.load_machine", return_value=paths.machine),
            patch("sys.argv", ["winmac-pr-bench", "status", "--watch"]),
            patch("time.sleep", side_effect=KeyboardInterrupt),
            contextlib.redirect_stderr(io.StringIO()) as err,
            patch("os.umask"),
        ):
            self.assertEqual(cli.main(), 130)
        self.assertIn("Stopped watching", err.getvalue())
        self.assertEqual(state.Queue(readonly=True).jobs[self.key]["state"], "building")
