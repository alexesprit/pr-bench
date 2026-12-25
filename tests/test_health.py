"""No lab scripts are run. Exercise the idle gate against stock-shaped output."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from prbench import live
from prbench.failures import GPUFailure, Halt, RunnerFailure, inspect_run


class Health(unittest.TestCase):
    def setUp(self):
        self.ps = "1 1 launchd launchd"
        self.gpu = '"In use system memory"=30000'

        def output(command, *args, **kwargs):
            if command == "ps":
                return self.ps
            if isinstance(self.gpu, Exception):
                raise self.gpu
            return self.gpu

        self.enterContext(patch("prbench.live.out", side_effect=output))

    def test_teardown(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "launcher.log"
            log.write_text("[bench-mac] [measured] killing surviving game pid=543")
            survivors = live.survivor_pids(log)
            self.assertEqual(survivors, [543])
            self.assertTrue(live.idle(123, "fixture.exe", survivors)["processes_clear"])
            for process in (
                "543 1234 app game",
                "100 123 bash helper",
                "100 1 /bin/wine wine",
                "100 1 wine64-preloader launch",
                "222 1 game fixture.exe",
                "",
            ):
                self.ps = process
                with self.subTest(process=process), self.assertRaises(Halt):
                    live.idle(123, "fixture.exe", survivors)
            log.write_text("killing surviving game pid=?")
            with self.assertRaises(Halt):
                live.survivor_pids(log)

    def test_health_requires_positive_evidence(self):
        for value in ("", subprocess.CalledProcessError(1, "ioreg"), '"In use system memory"=3000000000'):
            self.gpu = value
            with (
                self.subTest(value=value),
                patch("prbench.live.time.monotonic", side_effect=[0, 46]),
                self.assertRaises(Halt),
            ):
                live.idle()

    def test_exit_code_or_generic_watchdog_is_insufficient(self):
        with tempfile.TemporaryDirectory() as temp:
            dest = Path(temp) / "A1"
            dest.mkdir()
            for text in ("", "[bench-mac] watchdog timeout reached", "GPU/CRASH EARLY EXIT: SIGABRT"):
                dest.with_suffix(".log").write_text(text)
                with self.assertRaises(Halt):
                    inspect_run(dest, {}, 1)

    def test_only_correlated_access_violations_can_retry(self):
        with tempfile.TemporaryDirectory() as temp:
            dest = Path(temp) / "A-prep1"
            warmup = dest / "warmup-1"
            warmup.mkdir(parents=True)
            meta = dest / "run-meta.json"
            meta.write_text('{"abort_reason":"gpu_fault:unhandled exception 0xc0000005"}')
            (warmup / "winmac.log").write_text("unhandled exception 0xc0000005")
            with self.assertRaises(RunnerFailure) as missing:
                inspect_run(dest, {}, 1)
            self.assertIsNone(missing.exception.kind)
            (dest / "winmac.log").write_text("WinMac: unhandled exception 0xc0000005")
            with self.assertRaises(RunnerFailure) as confirmed:
                inspect_run(dest, {}, 1)
            self.assertEqual(confirmed.exception.kind, "cpu")
            meta.write_text('{"abort_reason":"gpu_fault:SIGSEGV"}')
            (dest / "winmac.log").write_text("SIGSEGV")
            with self.assertRaises(RunnerFailure) as signal:
                inspect_run(dest, {}, 1)
            self.assertIsNone(signal.exception.kind)

    def test_cpu_does_not_hide_device_fault(self):
        with tempfile.TemporaryDirectory() as temp:
            dest = Path(temp) / "B1"
            dest.mkdir()
            log = dest / "winmac.log"
            (dest / "run-meta.json").write_text('{"abort_reason":"gpu_fault:unhandled exception 0xc0000005"}')
            log.write_text("unhandled exception 0xc0000005\ngpu_errors\x1b[0m=1")
            with self.assertRaisesRegex(Halt, "gpu_errors"):
                inspect_run(dest, {}, 1)
            self.assertIn("gpu_errors=1", live.scan([log], {}))

    def test_watchdog_allows_runner_to_write_gpu_abort_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dest = root / "A-prep1"
            dest.mkdir()
            meta = dest / "run-meta.json"
            meta.write_text('{"abort_reason":null}')
            (dest / "winmac.log").write_text("MTL4CommandQueueErrorDomain code=1 iogpu=2")
            runner = Mock(pid=123, returncode=7)
            runner.poll.side_effect = [None, 7]
            runner.wait.side_effect = lambda **_: meta.write_text(
                '{"abort_reason":"gpu_fault:MTL4CommandQueueErrorDomain"}'
            )
            monitor = live.Live(Mock(refresh=True), 42)
            with (
                patch.object(monitor, "check"),
                patch("prbench.live.thermal", return_value=0),
                patch("prbench.live.subprocess.Popen", return_value=runner),
                patch("prbench.live.drain_group"),
                self.assertRaises(GPUFailure),
            ):
                monitor.process(
                    ["fixture"],
                    {"tree": root, "game": "fixture.exe", "env": {}},
                    dest.with_suffix(".log"),
                    dest,
                )
            runner.send_signal.assert_not_called()
            self.assertIn("gpu_fault:", meta.read_text())
            self.assertTrue(monitor.last["teardown"]["processes_clear"])
