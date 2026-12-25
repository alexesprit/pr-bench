"""Real PTY/process signals against production supervisors and inert programs."""

import errno
import json
import os
import pty
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

SCRIPT = Path(__file__).resolve()


def event(root, name):
    with (root / "events").open("a") as f:
        print(json.dumps([name, os.getpid(), os.getpgrp()]), file=f)


def rows(root):
    path = root / "events"
    return [json.loads(row) for row in path.read_text().splitlines()] if path.exists() else []


def child(root, phase):
    nested = None
    if phase in ("live", "uncooperative"):
        nested = subprocess.Popen([sys.executable, SCRIPT, "child", root, "nested"], start_new_session=True)

    def received(sig, _):
        event(root, phase + "-signal-" + signal.Signals(sig).name)
        if phase == "uncooperative":
            return
        if nested:
            nested.terminate()
            nested.wait(2)
        raise SystemExit(17)

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, received)
    if nested:
        while not any(row[0] == "nested-ready" for row in rows(root)):
            time.sleep(0.01)
        (root / "flight/run-meta.json").write_text("{}")
    event(root, phase + "-ready")
    while True:
        time.sleep(0.1)


def worker(root, phase):
    if phase == "direct-offline":
        child(root, "offline")
        return
    from prbench import builds, execute, gpu, live
    from prbench.failures import Halt

    def idle(group=None, *_):
        if group is not None:
            try:
                listing = subprocess.check_output(["/bin/ps", "-axo", "pgid=,state="], text=True)
                if any(
                    int(g) == group and not state.startswith("Z")
                    for g, state in (line.split() for line in listing.splitlines())
                ):
                    raise Halt(f"fixture group {group} survives")
            except ProcessLookupError:
                pass
        return {"wine_idle": True, "processes_clear": True, "agx_bytes": 0}

    live.idle = gpu.idle = idle
    live.thermal = lambda: 0
    jobs = {"fixture": {"state": "warming"}}
    q = SimpleNamespace(refresh=True, save=lambda *a, **kw: None, check_lock=lambda _: None, jobs=jobs)
    with (root / "lease").open("x") as lease:
        runtime = live.Live(q, lease.fileno())
        runtime.check = lambda: None
        runtime.job_key = "fixture"
        arm = {"tree": str(root), "game": "dummy.exe", "env": {}, "runtime": "rosetta"}
        try:
            with execute.session(runtime):
                if phase == "cooldown":
                    event(root, phase + "-ready")
                    runtime.cooldown(60)
                elif phase == "recovery-cooldown":
                    q.save = lambda *a, **kw: (
                        event(root, phase + "-ready") if a[-1] == "GPU recovery cooldown" else None
                    )
                    gpu.kernel = lambda *a: {"events": [], "count": 0, "probe_visible": True}
                    gpu.validate(
                        q, {"id": "fixture"}, {}, runtime, {"at": time.time()}, {"cooldown_seconds": 60}
                    )
                elif phase == "parallel":
                    compiler = root / "compiler.bash"
                    prefix = shlex.join([sys.executable, str(SCRIPT), "child", str(root)])
                    compiler.write_text("exec " + prefix + ' "parallel-$' + '{PWD##*/}"\n')
                    builds.COMPILE = compiler
                    arms = {}
                    for key in ("A", "B"):
                        tree = root / key
                        (tree / "target").mkdir(parents=True)
                        arms[key] = arm | {
                            "tree": str(tree),
                            "revision": "fixture",
                            "env": {"CARGO_TARGET_DIR": str(tree / "target")},
                        }
                    builds.compile_pair(runtime, {"id": "fixture", "arms": arms, "build_jobs": 1}, root, {})
                elif phase == "probe-build":
                    helper = root / "build-probe.bash"
                    helper.write_text(
                        "exec " + shlex.join([sys.executable, str(SCRIPT), "child", str(root), phase])
                    )
                    gpu.WINMAC_HELPERS = root
                    recovery = root / "recovery"
                    recovery.mkdir()
                    gpu.build(recovery, runtime)
                elif phase == "probe":
                    fake_wine = root / "wine-fixture"
                    fake_wine.write_text(
                        "#!/bin/sh\nexec "
                        + shlex.join([sys.executable, str(SCRIPT), "child", str(root), "probe"])
                        + "\n"
                    )
                    fake_wine.chmod(0o700)

                    def fake_build(folder, runtime):
                        files = tuple(folder / n for n in ("probe.exe", "fixture.dll", "fixture.so"))
                        for path in files:
                            path.write_text("synthetic")
                        return files

                    gpu.build = fake_build
                    arm["env"] = {"WINE": str(fake_wine), "WINMAC_METAL4_CMD": "1"}
                    gpu.probe(runtime, arm, root / "recovery", {})
                elif phase == "offline-real":
                    runner = root / "offline.py"
                    runner.write_text(
                        "import subprocess\n"
                        "def run_offline_prewarm(repro, repo, game, dest, cache, env):\n"
                        f"    return subprocess.run({[sys.executable, str(SCRIPT), 'child', str(root), phase]!r}).returncode == 0\n"
                    )
                    live.paths.machine = SimpleNamespace(runner=runner)
                    runtime.verify = lambda *_: {}
                    arm["cache"] = str(root / "cache")
                    runtime.prewarm(
                        {
                            "prewarm_jobs": {"only": 1, "recent": 1},
                            "pipeline_quiet_seconds": 5,
                            "pipeline_timeout_seconds": 90,
                        },
                        arm,
                        {"path": str(root / "flight")},
                        {},
                    )
                else:
                    dest = None if phase == "serial" else root / "flight"
                    if dest:
                        dest.mkdir()
                    runtime.process(
                        [sys.executable, SCRIPT, "child", root, phase], arm, root / "run.log", dest
                    )
        except KeyboardInterrupt:
            event(root, "interrupted" if "teardown" not in jobs["fixture"] else "interrupted-unverified")
            return
        except Halt as exc:
            event(root, "halt-" + str(exc))
            if jobs["fixture"].get("teardown", {}).get("state") == "unresolved":
                event(root, "teardown-unresolved")
            return
        event(root, "returned")


def case(phase, trigger, external):
    with tempfile.TemporaryDirectory(prefix="prbench-signal-") as tmp:
        root = Path(tmp).resolve()
        env = os.environ | {"PYTHONDONTWRITEBYTECODE": "1", "HOME": str(root)}
        pid, master = pty.fork()
        if pid == 0:
            args = [sys.executable, str(SCRIPT), "worker", str(root), phase]
            if external:
                args = ["/usr/bin/caffeinate", "-i", *args]
            os.execve(args[0], args, env)
        out = b""
        reaped = False
        ready = (
            {"parallel-A-ready", "parallel-B-ready"}
            if phase == "parallel"
            else {("offline" if phase == "direct-offline" else phase) + "-ready"}
        )

        def drain():
            nonlocal out
            if select.select([master], [], [], 0.04)[0]:
                try:
                    out += os.read(master, 65536)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                time.sleep(0.02)

        try:
            limit = time.monotonic() + 6
            while not ready <= {r[0] for r in rows(root)} and time.monotonic() < limit:
                drain()
            if not ready <= {r[0] for r in rows(root)}:
                return {"fixture_error": out.decode(errors="replace"), "events": rows(root)}
            if trigger in ("tty", "repeated"):
                os.write(master, b"\x03")
                if trigger == "repeated":
                    time.sleep(0.1)
                    os.write(master, b"\x03")
            else:
                os.kill(pid, getattr(signal, trigger))
            start = time.monotonic()
            limit = 26 if phase == "uncooperative" else 6
            while time.monotonic() - start < limit:
                if os.waitpid(pid, os.WNOHANG)[0]:
                    reaped = True
                    break
                drain()
            drain()
            return {
                "exited": reaped,
                "elapsed": round(time.monotonic() - start, 3),
                "ack": b"Stopping at a safe runner boundary" in out,
                "events": rows(root),
                "output": out.decode(errors="replace"),
            }
        finally:
            members = {r[1] for r in rows(root)} | {pid}
            roster = subprocess.check_output(["/bin/ps", "-axo", "pid=,command="], text=True)
            for line in roster.splitlines():
                number, command = line.split(maxsplit=1)
                if int(number) in members and str(SCRIPT) in command and str(root) in command:
                    try:
                        os.kill(int(number), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            if not reaped:
                os.waitpid(pid, 0)
            os.close(master)


class SignalTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "uses the macOS caffeinate session helper")
    def test_real_pty_and_os_signals(self):
        matrix = [
            (p, "tty", False)
            for p in (
                "parallel",
                "serial",
                "offline-real",
                "live",
                "cooldown",
                "probe",
                "probe-build",
                "recovery-cooldown",
                "uncooperative",
            )
        ]
        matrix += [
            ("live", "tty", True),
            ("offline-real", "repeated", True),
            ("offline-real", "SIGTERM", False),
            ("offline-real", "SIGHUP", False),
        ]
        for phase, trigger, external in matrix:
            with self.subTest(phase=phase, trigger=trigger, external=external):
                result = case(phase, trigger, external)
                self.assertTrue(result.get("exited"), result)
                self.assertTrue(result["ack"], result)
                events = [row[0] for row in result["events"]]
                if phase == "uncooperative":
                    self.assertIn("uncooperative-signal-SIGINT", events)
                    self.assertIn("uncooperative-signal-SIGTERM", events)
                    self.assertIn("teardown-unresolved", events)
                    self.assertNotIn("interrupted", events)
                else:
                    self.assertIn("interrupted", events, result)
                    if phase == "live":
                        self.assertIn("live-signal-SIGINT", events)
                        self.assertIn("nested-signal-SIGTERM", events)
                    elif phase == "parallel":
                        self.assertIn("parallel-A-signal-SIGTERM", events)
                        self.assertIn("parallel-B-signal-SIGTERM", events)
                    elif not phase.endswith("cooldown"):
                        self.assertIn(f"{phase}-signal-SIGTERM", events)


if __name__ == "__main__":
    if sys.argv[1:2] in (["worker"], ["child"]):
        run = worker if sys.argv[1] == "worker" else child
        run(Path(sys.argv[2]), sys.argv[3])
    else:
        unittest.main()
