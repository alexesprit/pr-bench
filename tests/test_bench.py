"""Offline integration using temporary Git history, synthetic flights and a synthetic scorer."""

import contextlib
import copy
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from prbench import cli, execute, live, paths, resources, seeds, state, title_data
from prbench.config import load
from prbench.revisions import git, out

EXPLICIT = {
    "id": "flags",
    "baseline": {"revision": "main"},
    "candidate": {"revision": "main", "env": {"WINMAC_METAL_FAST_SLOTS": "$(never run)"}},
}


def config(*items, **defaults):
    return load(json.dumps({"version": 1, "defaults": defaults, "experiments": items}))


def fake_prewarm(cache, dest, jobs):
    archive = cache / "metal-cache-m4-v2-f1010-fixture"
    archive.mkdir(exist_ok=True)
    (archive / "pipelines-g-00.metallib").write_text("offline verified")
    for phase, count in jobs.items():
        content = f"pr-bench prewarm {phase} jobs={count}\n"
        if phase == "only":
            content += "1 of 1 containers (100%), 1 s; 0 cached, 1 translated, 0 refused\ncontainers   1 in 1 s: 0 already cached, 1 translated, 0 refused\n"
        (dest / f"prewarm-{phase}.log").write_text(content)


def fake_runner(args, a, dest, mode, jobs=None):
    """Consume the actual argv vector and emit minimal VIrage and Metal evidence."""

    def opt(k):
        return args[args.index("--" + k) + 1]

    env = dict(args[i + 1].split("=", 1) for i, k in enumerate(args) if k == "--env")
    warm = opt("warmup") == "always"
    if a.get("native_helper"):
        assert env.get("_WINMAC_NATIVE_BUILT") == ("1" if warm else None)
    gated = "PRBENCH_QUIET" in env
    if gated:
        assert warm and env["WINMAC_PACE_32"] == "1"
        assert (Path(opt("mods-dir")) / "virage.dll").read_bytes() == b"fixture preparation mod"
    else:
        assert not warm and "WINMAC_PACE_32" not in env and "PRBENCH_QUIET" not in env
        assert (Path(opt("mods-dir")) / "virage.dll").read_bytes() == b"fixture standard mod"
    if mode == "relink":
        (Path(opt("repo")) / "target/x86_64-pc-windows-gnullvm/release/winmac.exe").write_text("changed")
    if mode in ("pipeline_quiet_timeout", "pipeline_log_unavailable"):
        assert gated
        folder = dest / "warmup-1"
        folder.mkdir(parents=True)
        (folder / "run-meta.json").write_text(json.dumps({"abort_reason": "bench_error:" + mode}))
        return 1
    assert opt("max-warm-passes") == str(int(warm))
    offline = opt("prewarm") == "always"
    assert warm or not offline
    assert git(opt("repo"), "rev-parse", "HEAD") == a.get("revision", git(opt("repo"), "rev-parse", "HEAD"))
    assert opt("out-dir") == str(dest)
    validation_crash = mode == "validation-cpu"
    if validation_crash:
        assert warm
        (dest / "warmup-1").mkdir(parents=True)
        (dest / "warmup-1/run-meta.json").write_text('{"abort_reason":null}')
        mode = "cpu"
    if mode in (
        "reset",
        "cpu",
        "camera",
        "timeout",
        "gpu",
        "gpu-count",
        "unknown",
        "startup",
        "survivor",
        "shader",
    ):
        folder = dest / "warmup-1" if warm and not validation_crash else dest
        folder.mkdir(parents=True, exist_ok=validation_crash)
        reasons = {
            "cpu": "gpu_fault:unhandled exception 0xc0000005",
            "reset": "gpu_fault:MTL4CommandQueueErrorDomain",
            "camera": "bench_error:script_camera_not_created",
            "timeout": "hard_deadline",
            "gpu": "gpu_fault:unhandled exception 0xc0000005",
            "startup": "bench_error:player_or_scene_unavailable",
            "survivor": "log_stall",
            "gpu-count": "hard_deadline",
        }
        meta = {"abort_reason": reasons.get(mode)}
        (folder / "run-meta.json").write_text(json.dumps(meta))
        (folder / "winmac.log").write_text(
            {
                "cpu": "unhandled exception 0xc0000005",
                "reset": "MTL4CommandQueueErrorDomain iogpu=11",
                "gpu": "IOGPU access denied",
                "survivor": "failed process teardown",
                "shader": "shader compilation failed",
            }.get(mode, "")
        )
        if mode == "gpu-count":
            (folder / "score.json").write_text(json.dumps({"overall": {"gpu_errors": 1}}))
        if mode == "camera":
            (folder / "phase-markers.json").write_text(
                '[{"event":"error","name":"script_camera_not_created"}]'
            )
        print(
            {
                "unknown": "GPU/CRASH EARLY EXIT: unknown",
                "reset": "GPU/CRASH EARLY EXIT: MTL4CommandQueueErrorDomain iogpu=11",
                "cpu": "GPU/CRASH EARLY EXIT: unhandled exception 0xc0000005\n[bench-mac] killing surviving game pid=99070",
                "timeout": "watchdog timeout reached",
            }.get(mode, "runner failed"),
            flush=True,
        )
        return 1
    root = Path(opt("cache-dir"))
    (root / ".bench-warm.json").write_text("{}")
    (root / "metal-cache-m4-v2-f1010-fixture").mkdir(exist_ok=True)
    (root / "metal-cache-m4-v2-f1010-fixture/pipelines-g-00.metallib").write_text("fake")
    (dest / "metrics").mkdir(parents=True)
    if warm:
        for file in ("warmup-1/run-meta.json",):
            (dest / file).parent.mkdir(exist_ok=True)
            (dest / file).write_text("{}")
        for phase, count in (jobs or {}).items() if offline else ():
            content = f"pr-bench prewarm {phase} jobs={count}\n"
            if phase == "only":
                content += "26503 of 26503 containers (100%), 18 s; all files so far: 25680 cached, 1 translated, 208 refused\ncontainers   25889 in 18.1 s: 25680 already cached, 1 translated, 208 refused\nmetal_archive compiler=metal4 enabled=1 shards_loaded=3 shards_written=1 failures=0\n"
            (dest / f"prewarm-{phase}.log").write_text(content)
    meta = {
        "repo": opt("repo"),
        "repo_sha": git(opt("repo"), "rev-parse", "--short", "HEAD"),
        "runtime": opt("runtime"),
        "game": opt("game"),
        "mod_dll": str(Path(opt("mods-dir")) / "virage.dll"),
        "console": opt("console"),
        "track": opt("track"),
        "env_overrides": env,
        "passes": [{"index": 1, "zone": "downtown", "seconds": 60}],
        "cache_policy": {
            "cache_dir": str(root),
            "max_warm_passes": int(warm),
            "would_offline_prewarm": offline,
            "would_live_warmup": warm,
        },
    }
    (dest / "run-meta.json").write_text(json.dumps(meta))
    events = [
        {
            "event": event,
            "name": name,
            "wall_utc": f"2026-01-01T00:{s // 60:02}:{s % 60:02}Z",
            "qpc_ticks": s,
            "qpc_hz": 1,
        }
        for event, name, s in [
            ("pass", "1", 0),
            ("phase", "warmup", 1),
            ("phase", "flight", 15),
            ("finish", "flyover", 75),
            ("finish", "session", 76),
        ]
    ]
    if gated:

        def marker(event, name, t):
            return {"event": event, "name": name, "qpc_ticks": t, "qpc_hz": 1}

        events[2:2] = [marker("pipeline_wait", "before", 1), marker("pipeline_ready", "before", 15)]
        events[-1:-1] = [marker("pipeline_wait", "after", 75), marker("pipeline_ready", "after", 80)]
        events[-1].update(qpc_ticks=81, wall_utc="2026-01-01T00:01:21Z")
        (dest / "warmup-1/run-meta.json").write_text(json.dumps(meta))
        (dest / "warmup-1/phase-markers.json").write_text(json.dumps(events))
        if mode == "no-wait":
            events.pop(-2)
    if mode == "incomplete":
        events.pop()
    (dest / "phase-markers.json").write_text(json.dumps(events))
    (dest / "metrics/virage.jsonl").write_text(
        json.dumps({"metric": "process.cpu_percent", "value": 915, "qpc_ns": 30_000_000_000})
    )
    (dest / "p1-flight-camera.csv").write_text("seconds,route_error_m\n60,0.1\n")
    fps = {"A1": 30.9, "B1": 32.6, "B2": 32.5, "A2": 31.1}.get(dest.name.split("-retry")[0], 31)
    drawable = env.get("WINMAC_METAL_DRAWABLE") or (
        "3440x1876" if opt("console") == "series-x" else "2560x1440"
    )
    if mode == "drift":
        drawable = "800x600"
    workload = a.get("workload", {}) | env
    log = f"""console        Xbox Series {opt("console")[-1].upper()}
Metal 4 command path active
virtual 3840x2160 UI scaled to {workload["WINMAC_OUTPUT"]}
MetalFX temporal scaler {workload.get("WINMAC_RENDER_SIZE", "1472x828")} -> {workload["WINMAC_OUTPUT"]}
frame-rate limit fps={env.get("WINMAC_FRAME_RATE", "60")}
selected lighting: hardware
{"frame generation not asked for" if opt("fg") == "0" else "MetalFX Frame Interpolation enabled"}
rosetta=true
WINMAC_RAY_QUERIES: walks programs={json.dumps(env.get("WINMAC_RAY_QUERIES", "").split(","))}
winmac_metal: shader cache {root}/pipeline (compiler=metal4, 18 shards read)
winmac_gpu::shader_cache: shader cache dir={root}/shaders
2026-01-01T00:00:30Z shaders from the cache and translated so far hits=3765 misses={80 if mode == "cold" else 0}
"""
    for t in range(21, 75, 5):
        log += (
            f"2026-01-01T00:{t // 60:02}:{t % 60:02}Z metal frame summary fps={fps} frame_ms={1000 / fps:.2f} "
            f"gpu_ms={995 / fps:.2f} upload_ms=1.2 drawable={drawable} gpu_errors=0 skipped=0 hitches=0 worst_ms=55\n"
        )
        log += f"2026-01-01T00:{t // 60:02}:{t % 60:02}Z metal cpu breakdown sync_ms=3.0 sub_ms=0.1 p50_ms=31 p95_ms=36 p99_ms=38 max_ms=55 over_100ms=0\n"
    if mode == "ansi":
        log = log.replace("fps=", "\x1b[3mfps\x1b[0m=").replace("drawable=", "drawable\x1b[0m=")
    if mode == "wrong-settings":
        log = log.replace("limit fps=120", "limit fps=30").replace("3440x1876", "4484x2464")
    if mode == "compiler-drift":
        log = log.replace("compiler=metal4", "compiler=metal3")
    if mode == "command-drift":
        log = log.replace("Metal 4 command path active\n", "")
    (settings,) = (Path(opt("repo")).parent / "data").glob("*/settings.ini")
    log += f"settings       {env['WINMAC_DATA_DIR']}\\{settings.parent.name}\\settings.ini: 1 of 44 options set: motion_blur=off\n"
    if warm:
        (dest / "warmup-1/run-meta.json").write_text(json.dumps(meta))
        initial = log.replace("limit fps=120", "limit fps=30") if mode == "warm-cap" else log
        if mode == "no-compiler":
            initial = "\n".join(line for line in initial.splitlines() if "compiler=metal4" not in line) + "\n"
        (dest / "warmup-1/winmac.log").write_text(initial)
    if mode == "shared-settings":
        log = log.replace(env["WINMAC_DATA_DIR"], "Z:\\daily")
    (dest / "winmac.log").write_text(log)
    return 0


class Bench(unittest.TestCase):
    def setUp(self):
        buf = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.output = buf
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.base = base
        repo = self.repo = base / "source"
        out("git", "init", "-q", "-b", "main", repo)
        git(repo, "config", "user.email", "test@example.invalid")
        git(repo, "config", "user.name", "Fixture")
        scripts = repo / "tools/macos"
        scripts.mkdir(parents=True)
        for name in ("repro-native.sh", "winmac.sh", "metal-bridge.sh", "gnullvm-cc.sh"):
            (scripts / name).write_text('#!/bin/sh\n[ -z "${_WINMAC_WIN_BUILT:-}" ] || return 0\n')
        git(repo, "add", "tools")
        self.base_sha = self.commit("base")
        git(repo, "switch", "-qc", "topic")
        self.one = self.commit("one")
        self.two = self.commit("two")
        git(repo, "switch", "-qc", "other", self.base_sha)
        self.other = self.commit("other")
        git(repo, "switch", "-q", "topic")
        git(repo, "merge", "-q", "--no-edit", "other")
        self.merged = git(repo, "rev-parse", "HEAD")
        self.top = self.commit("top")
        git(repo, "switch", "-q", "main")
        self.main = self.commit("upstream")
        self.heads = {1: self.one, 2: self.two, 3: self.other, 4: self.top}
        self.mode = {}
        self.calls = []
        self.lease = self.enterContext(self.setup_lab())

    def commit(self, name):
        (self.repo / name).write_text(name)
        git(self.repo, "add", name)
        git(self.repo, "commit", "-qm", name)
        return git(self.repo, "rev-parse", "HEAD")

    @contextlib.contextmanager
    def setup_lab(self):
        def mock(target, value):
            self.enterContext(patch(target, value))

        def fake_cmd(obj, args, a, log, dest=None, *, jobs=None):
            name = dest.name if dest else log.stem
            if dest and args[1:2] == ["-c"]:
                log.touch()
                fake_prewarm(Path(a["cache"]), dest, jobs)
                return 0
            if not name.endswith("-bridge"):
                self.calls.append(name)
            ident = dest.parent.parent.name if dest else log.parent.parent.name
            mode = self.mode.get((ident, name), self.mode.get(name))
            if mode == "halt":
                raise state.Halt("IOGPU access denied")
            if mode == "stop":
                raise KeyboardInterrupt
            if mode in ("warm-metal", "offline-metal", "scored-metal"):
                if mode == "warm-metal":
                    with log.open("w") as stream, contextlib.redirect_stdout(stream):
                        fake_runner(args, a, dest, None, jobs)
                    folder = dest / "warmup-1"
                    (folder / "run-meta.json").write_text(
                        '{"abort_reason":"gpu_fault:MTL4CommandQueueErrorDomain"}'
                    )
                    (folder / "winmac.log").write_text(
                        "mtl4 submit failed: domain=MTL4CommandQueueErrorDomain code=1 iogpu=2"
                    )
                else:
                    dest.mkdir(exist_ok=True)
                    if mode == "offline-metal":
                        (dest / "prewarm-only.log").write_text(
                            "MTLCommandBufferErrorDomain: command buffer failed"
                        )
                    else:
                        (dest / "run-meta.json").write_text('{"abort_reason":')
                        (dest / "winmac.log").write_text("MTLCommandBufferErrorDomain: command buffer failed")
                log.write_text("runner failed")
                obj.last = {
                    "exit": 7,
                    "teardown": {"agx_bytes": 1048576, "wine_idle": True, "processes_clear": True},
                }
                return 7
            if mode in ("reset", "reset-busy"):
                dest.mkdir(exist_ok=True)
                log.write_text("GPU/CRASH EARLY EXIT MTL4CommandQueueErrorDomain")
                (dest / "run-meta.json").write_text(
                    '{"abort_reason":"gpu_fault:MTL4CommandQueueErrorDomain"}'
                )
                (dest / "winmac.log").write_text(
                    "present_real failed MTL4CommandQueueErrorDomain code=1 iogpu=11"
                )
                obj.last = {
                    "exit": 1,
                    "teardown": {"agx_bytes": 1048576, "wine_idle": True, "processes_clear": mode == "reset"},
                }
                return 1
            if mode == "fail":
                if dest:
                    log.write_text("[bench-mac] [measured] WinMac exited early (code=1)")
                return 1
            if dest:
                with log.open("w") as stream, contextlib.redirect_stdout(stream):
                    rc = fake_runner(args, a, dest, mode, jobs)
                return 2 if mode == "cold" and "-prep" in name else rc
            root = Path(a["tree"]) / "target"
            bridge = a["env"]["BRIDGE_DIR"]
            for suffix in (
                f"{bridge}/x86_64-windows/winmac_metal.dll",
                f"{bridge}/x86_64-unix/winmac_metal.so",
                f"{bridge}/arm64-unix/winmac_metal.dylib",
                f"{bridge}/gpu-family",
                "x86_64-pc-windows-gnullvm/release/winmac.exe",
            ):
                p = root / suffix
                p.parent.mkdir(exist_ok=True, parents=True)
                p.write_text("fixture")
            return 0

        runner = self.base / "runner"
        runner.mkdir()
        (runner / "run-bench-mac.py").write_text(
            "import tomllib\nfrom types import SimpleNamespace\n"
            "def resolve_track_path(spec, tracks):\n"
            "    return tracks / 'downtown.toml' if spec == 'downtown' else tracks / spec\n"
            "def load_track(path, tracks):\n"
            "    return [SimpleNamespace(env={}, **tomllib.loads(path.read_text()))]\n"
        )
        shutil.copyfile(Path(__file__).with_name("synthetic_scorer.py"), runner / "score-bench-log.py")
        tracks = self.base / "virage/tracks"
        tracks.mkdir(parents=True)
        (tracks / "downtown.toml").write_text('zone = "downtown"\nseconds = 60\n')
        (self.base / "standard.dll").write_bytes(b"fixture standard mod")
        (self.base / "preparation.dll").write_bytes(b"fixture preparation mod")
        (self.base / "converter.dylib").touch()
        (self.base / "runtime/bin").mkdir(parents=True)
        (self.base / "game").mkdir()
        file = self.base / "config.yaml"
        file.write_text(
            "version: 1\npaths:\n  application_dir: app\n  cache_dir: caches\n"
            "  data_dir: source data\n  runner_dir: runner\n  virage_tracks: virage/tracks\n"
            "  virage_mod: standard.dll\n  virage_preparation_mod: preparation.dll\n"
            "  game_exe: game/synthetic.exe\n  wine: runtime/bin/wine\n"
            "  metal_converter: converter.dylib\n  wine_prefix: benchmark prefix\n"
        )
        self.enterContext(patch.dict(os.environ, WINMAC_PR_BENCH_CONFIG=str(file)))
        mock("prbench.paths.lease_path", lambda: self.base / "execution.lock")
        self.title = self.base / "source data/7952987A"
        self.title.mkdir(parents=True)
        mock("prbench.paths.machine", paths.load_machine())
        mock("prbench.revisions.source", lambda repo: repo if Path(repo).is_absolute() else str(self.repo))
        mock("prbench.plan.prerequisites", lambda *_: {})
        mock("prbench.live.verify_wine", lambda *_, **__: None)
        mock("prbench.live.shutil.which", lambda name, **_: name if name.endswith("-gcc") else None)
        mock(
            "prbench.plan.fingerprint",
            lambda rows: {
                "chip": "Fixture Silicon",
                "files": {
                    str(self.base / "converter.dylib"): "fixture",
                    str(self.base / "standard.dll"): live.digest(self.base / "standard.dll"),
                    str(self.base / "preparation.dll"): live.digest(self.base / "preparation.dll"),
                },
                "ram": 48 * 2**30,
                "logical_cpus": 18,
                "macOS": "26.6.2",
                "runner": "780ed76be2f0a959bb4e86ccc864ddbc22c97ecc",
            },
        )
        mock("prbench.live.Live.process", fake_cmd)
        mock("prbench.live.power", lambda: "AC")
        mock("prbench.live.idle", lambda *_: None)
        mock("prbench.execute.idle", lambda: None)
        mock("prbench.execute.session", lambda live: contextlib.nullcontext())
        mock("prbench.live.time.sleep", lambda _: None)
        with state.exclusive() as lease:
            yield lease

    def prepared(self, item):
        if "pr" not in item or "provenance" in item:
            return item
        number = item["pr"]
        return (
            {
                "baseline": {"revision": self.base_sha},
                "provenance": {
                    "url": f"https://github.com/example/winmac/pull/{number}",
                    "title": "Synthetic PR",
                    "original_head": self.heads[number],
                    "upstream_main": self.main,
                    "dependencies": [],
                    "adaptations": [],
                },
            }
            | item
            | {"candidate": {"revision": self.heads[number]} | item.get("candidate", {})}
        )

    def config(self, *items, **defaults):
        return config(*(self.prepared(item) for item in items), **({"threshold_percent": 3} | defaults))

    def test_demo(self):
        source = self.base / "mock.yaml"
        source.write_text(
            json.dumps(
                {
                    "version": 1,
                    "defaults": {"threshold_percent": 3},
                    "experiments": [
                        self.prepared({"pr": 2, "notes": "Synthetic fixture only"}),
                        EXPLICIT | {"notes": "Synthetic fixture only"},
                    ],
                }
            )
        )
        with (
            patch.object(cli, "exclusive", lambda: contextlib.nullcontext(self.lease)),
        ):
            for command in (
                ["plan", str(source)],
                ["run", str(source)],
                ["status"],
                ["report"],
                ["clean", "--dry-run"],
            ):
                with patch("sys.argv", ["winmac-pr-bench", *command]):
                    self.assertEqual(cli.main(), 0, self.output.getvalue())
                if command[0] == "plan":
                    self.heads.clear()
        q = state.Queue()
        for j in q.jobs.values():
            self.assertEqual(j["result"], "Improvement")
            a = j["attempts"][0]
            self.assertEqual([r["label"] for r in a["runs"]], ["A-prep1", "B-prep1", "A1", "B1", "B2", "A2"])
            self.assertAlmostEqual(a["comparison"]["overall"]["fps_mean"]["percent"], 5.0)
            self.assertTrue(all(r["action"] == "removed" for r in a["cleanup"]))
        self.assertIn("Activation unknown", (q.folder / "pr-2-results.md").read_text())
        self.assertIn("$(never run)", (q.folder / "flags-results.md").read_text())
        md = (q.folder / "pr-2-results.md").read_text()
        for label in (
            "Synthetic PR",
            "raw/pr-2/1/A1/score.json",
            "Window p95",
            "Δ B−A",
            "results.json",
            "observed free-space change",
        ):
            self.assertIn(label, md)
        for label in ("~~~json", "WINMAC_CACHE_DIR", "env_overrides", str(self.base)):
            self.assertNotIn(label, md)
        self.assertLess(len(md), 9000)
        evidence = json.loads((q.folder / "results.json").read_text())
        self.assertIn("WINMAC_CACHE_DIR", evidence["plan"]["experiments"][0]["arms"]["A"]["env"])
        a = evidence["jobs"]["pr-2"]["attempts"][0]
        self.assertTrue(a["builds"]["A"])
        self.assertEqual(a["runs"][2]["score"]["overall"]["p95_ms"], 36)
        self.assertEqual(a["runs"][2]["geometry"]["internal"], "1472x828")
        self.assertAlmostEqual(a["comparison"]["overall"]["fps_mean"]["delta"], 1.55)
        self.assertEqual({r["resource"] for r in a["cleanup"]}, {"cache", "worktree", "build", "data"})
        self.assertTrue(all("free_bytes_delta" in r and "KiB" in r for r in a["cleanup"]))
        self.assertEqual(a["cleanup"], q.jobs["pr-2"]["attempts"][0]["cleanup"])
        self.assertTrue(
            all(type(r["KiB"]) is int and type(r["free_bytes_delta"]) is int for r in a["cleanup"])
        )
        for phase in (
            "prepare",
            "build",
            "scored",
            "warm_adapter",
            "shader_prewarm",
            "live_warmup",
            "analysis",
            "cooldown",
            "cleanup",
        ):
            self.assertGreaterEqual(a["phase_totals"][phase], 0)

    def test_locked_shader_workers(self):
        q = state.create(self.config(EXPLICIT, {"pr": 1, "shader_jobs": 1}))
        jobs = [e["prewarm_jobs"] for e in state.Queue().spec["experiments"]]
        self.assertEqual(jobs, [{"only": 18, "recent": 1}, {"only": 1, "recent": 1}])
        self.assertEqual(execute.execute(q, self.lease), 0)
        for job, expected in zip(q.jobs.values(), jobs):
            runs = job["attempts"][0]["runs"]
            self.assertEqual(
                [r.get("prewarm_jobs") for r in runs], [expected, expected, None, None, None, None]
            )
        self.assertIn("shader translation 18", (q.folder / "flags-results.md").read_text())

    def test_revision_lock(self):
        q = state.create(self.config({"pr": 1}, {"pr": 2}, EXPLICIT))
        self.heads.clear()
        a, b, control = state.Queue().spec["experiments"]
        self.assertEqual([a["arms"][k]["revision"] for k in "AB"], [self.base_sha, self.one])
        self.assertEqual([b["arms"][k]["revision"] for k in "AB"], [self.base_sha, self.two])
        self.assertEqual(control["arms"]["A"]["revision"], self.main)
        (q.folder / "plan.lock.json").write_text("{}")
        with self.assertRaises(ValueError):
            state.Queue()

    def test_prepared_dependencies_and_original_sha(self):
        item = self.prepared({"pr": 4, "baseline": {"revision": self.merged}})
        item["provenance"]["dependencies"] = [
            {"pr": 1, "original_head": self.one, "applied_revision": self.one},
            {"pr": 3, "original_head": self.other, "applied_revision": self.other},
        ]
        item["provenance"]["adaptations"] = ["Kept the new initialization order during conflict resolution."]
        q = state.create(self.config(item))
        e = q.spec["experiments"][0]
        self.assertEqual(e["arms"]["A"]["revision"], self.merged)
        self.assertEqual(e["pull"], item["provenance"] | {"number": 4})
        with self.assertRaisesRegex(ValueError, "preparation provenance"):
            config({"pr": 4})
        with self.assertRaisesRegex(ValueError, "full SHAs"):
            self.config(item | {"baseline": {"revision": "main"}})

    def test_validation(self):
        for extra in (
            {"typo": 3},
            {"env": {"WINMAC_CACHE_DIR": "/"}},
            {"env": {"WINMAC_X": 1}},
            {"cleanup": {"all": True}},
            {"candidate": {"checks": [{"run": "bad"}]}},
            {"env": {"WINMAC_METAL_SHADER_WATCH": "1"}},
            {"fg": 1},
            {"cooldown_seconds": 0},
        ):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.config(EXPLICIT | extra)
        with self.assertRaises(ValueError):
            load("version: 1\nversion: 1\nexperiments: [{pr: 1}]")
        self.assertEqual(
            load((Path(__file__).resolve().parents[1] / "examples/experiments.yaml").read_text(), self.base)[
                0
            ]["track"],
            "downtown",
        )

    def test_interruption(self):
        q = state.create(self.config({"pr": 1}, EXPLICIT))
        self.mode["B1"] = "stop"
        with self.assertRaises(KeyboardInterrupt):
            execute.execute(q, self.lease)
        self.heads.clear()
        self.mode.clear()
        q = state.Queue()
        execute.execute(q, self.lease)
        self.assertEqual(len(q.jobs["pr-1"]["attempts"]), 2)
        self.assertEqual(self.calls.count("A1"), 3)
        self.assertEqual(self.calls.count("A-prep1"), 2)
        self.assertEqual(self.calls.count("B-build"), 2)
        before = self.calls[:]
        execute.execute(state.Queue(), self.lease)
        self.assertEqual(before, self.calls)

    def test_unverified_child_boundary_blocks_resume_and_retry(self):
        q = state.create(self.config({"pr": 1}, EXPLICIT))
        runner = live.Live(q, self.lease)
        runner.job_key = "pr-1"
        q.save("pr-1", "building", "A")
        with self.assertRaisesRegex(state.Halt, "unresolved teardown"), runner.child_boundary("A-build.log"):
            pending = state.Queue(q.folder.name)
            self.assertEqual(pending.jobs["pr-1"]["teardown"]["state"], "pending")
            raise OSError("process inventory unavailable")
        saved = state.Queue(q.folder.name)
        self.assertEqual(saved.jobs["pr-1"]["teardown"]["state"], "unresolved")
        for retry in (None, "flags"):
            with self.assertRaisesRegex(state.Halt, "unresolved teardown"):
                execute.execute(saved, self.lease, retry)
        self.assertFalse(self.calls)

    def test_activation(self):
        q = state.create(self.config({"pr": 1, "candidate": {"checks": [{"log": "feature enabled"}]}}))
        execute.execute(q, self.lease)
        self.assertEqual(q.jobs["pr-1"]["result"], "Inconclusive")

    def test_fault(self):
        q = state.create(self.config({"pr": 1}, EXPLICIT))
        self.mode["B1"] = "halt"
        with self.assertRaises(state.Halt):
            execute.execute(q, self.lease)
        self.assertEqual(state.Queue().jobs["flags"]["state"], "pending")
        for line in ["IOGPU access denied", "gpu_errors=1", "MTL4CommandQueueErrorDomain", "GPU reset"]:
            self.assertRegex(line, live.FAULT)

    def gpu_fixture(self):
        def success(live, arm, root, event):
            event.update(token="test", readback=True)

        self.enterContext(
            patch("prbench.gpu.idle", return_value={"wine_idle": True, "processes_clear": True})
        )
        self.kernel = self.enterContext(
            patch("prbench.gpu.kernel", return_value={"count": 0, "probe_visible": True})
        )
        self.probe = self.enterContext(patch("prbench.gpu.probe", side_effect=success))
        self.mode["pr-1", "B2"] = "reset"

    def test_gpu_b2_recovery(self):
        self.gpu_fixture()
        q = state.create(self.config({"pr": 1}, threshold_percent=3))
        self.assertEqual(execute.execute(q, self.lease), 0)
        job = state.Queue().jobs["pr-1"]
        self.assertEqual(job["gpu_events"][0]["status"], "recovered")
        attempt = job["attempts"][0]
        self.assertEqual(
            [Path(r["path"]).name for r in execute.measured(attempt)],
            ["A1-retry1", "B1-retry1", "B2-retry1", "A2-retry1"],
        )
        self.assertEqual(attempt["result"], "Improvement")
        for label in ("A-build", "B-build", "A-prep1", "B-prep1"):
            self.assertEqual(self.calls.count(label), 1)
        self.assertNotIn("published_seed", job)
        self.assertIn("readback passed", (q.folder / "summary.md").read_text())
        self.assertTrue(all(r["superseded"] for r in attempt["runs"][2:5]))

    def test_gpu_queue_error_in_baseline_warmup_reuses_offline_preparation(self):
        self.gpu_fixture()
        self.mode = {("pr-1", "A-prep1"): "warm-metal"}
        q = state.create(self.config({"pr": 1}))
        self.assertEqual(execute.execute(q, self.lease), 0)
        job = q.jobs["pr-1"]
        event = job["gpu_events"][0]
        self.assertEqual(event["classification"], "GPU execution failure")
        self.assertEqual(event["side"], "A")
        self.assertIn("iogpu=2", event["evidence"])
        first, second = job["attempts"][0]["runs"][:2]
        self.assertFalse(first["valid"])
        self.assertTrue(second["reuse_offline"])
        self.assertEqual(self.calls.count("A-build"), 1)

    def test_gpu_failure_in_offline_prewarm_repeats_incomplete_preparation(self):
        self.gpu_fixture()
        self.mode = {("pr-1", "A-prep1"): "offline-metal"}
        q = state.create(self.config({"pr": 1}))
        self.assertEqual(execute.execute(q, self.lease), 0)
        attempt = q.jobs["pr-1"]["attempts"][0]
        self.assertTrue(attempt["quarantined"])
        self.assertFalse(attempt["runs"][1].get("reuse_offline", False))
        self.assertEqual(self.probe.call_count, 1)

    def test_gpu_failure_with_incomplete_metadata_restarts_abba(self):
        self.gpu_fixture()
        self.mode = {("pr-1", "B2"): "scored-metal"}
        q = state.create(self.config({"pr": 1}))
        self.assertEqual(execute.execute(q, self.lease), 0)
        attempt = q.jobs["pr-1"]["attempts"][0]
        self.assertEqual([r["label"] for r in execute.measured(attempt)], ["A1", "B1", "B2", "A2"])
        self.assertTrue(all(r["superseded"] for r in attempt["runs"][2:5]))
        self.assertEqual(self.calls.count("B-prep1"), 1)
        self.assertEqual(self.probe.call_count, 1)

    def test_gpu_baseline_retry_exhaustion_reports_baseline_and_continues(self):
        self.gpu_fixture()
        self.mode = {("pr-1", label): "warm-metal" for label in ("A-prep1", "A-prep2")}
        q = state.create(self.config({"pr": 1}, {"pr": 2}))
        self.assertEqual(execute.execute(q, self.lease), 1)
        job = q.jobs["pr-1"]
        self.assertEqual(q.jobs["pr-2"]["state"], "completed")
        self.assertIn("baseline A GPU failure", job["attempts"][0]["error"])
        self.assertNotIn("comparison", job["attempts"][0])
        self.assertNotIn("shared_baseline", job["attempts"][0])
        self.assertEqual(self.probe.call_count, 2)

    def test_recover_stopped_gpu_failure_across_cli_update(self):
        self.gpu_fixture()
        self.mode = {("pr-1", "A-prep1"): "warm-metal"}
        fingerprint = execute.recovery.plan.fingerprint([])
        internal = str(Path(execute.__file__))
        fingerprint["files"][internal] = "original CLI"
        with patch("prbench.plan.fingerprint", side_effect=lambda _: copy.deepcopy(fingerprint)):
            q = state.create(self.config({"pr": 1}))
            with patch("prbench.gpu.confirmation", return_value=None), self.assertRaises(state.Halt):
                execute.execute(q, self.lease)
            previous = (q.folder / "plan.lock.json").read_bytes()
            fingerprint["files"][internal] = "updated CLI"
            with self.assertRaisesRegex(ValueError, "locked tooling changed"):
                execute.recovery.authorize(q, "pr-1", self.lease, True)
            execute.recovery.authorize(q, "pr-1", self.lease, True, accept_cli_update=True)
            self.assertNotIn("gpu_events", q.jobs["pr-1"])
            fingerprint["runner"] = "changed runner"
            with self.assertRaisesRegex(ValueError, "locked tooling changed"):
                execute.recovery.authorize(q, "pr-1", self.lease, True, accept_cli_update=True)
            fingerprint["runner"] = q.spec["tools"]["runner"]
            execute.recovery.authorize(q, "pr-1", self.lease, False, accept_cli_update=True)
            self.mode.clear()
            self.assertEqual(execute.execute(state.Queue(), self.lease), 0)
            self.assertEqual((q.folder / "plan.lock.json").read_bytes(), previous)
            self.assertEqual(self.probe.call_count, 1)
            self.assertEqual(self.calls.count("A-build"), 1)

    def test_gpu_unstable_skip(self):
        self.gpu_fixture()
        self.mode["pr-1", "A1-retry1"] = "reset"
        q = state.create(self.config({"pr": 1}, {"pr": 2}))
        self.assertEqual(execute.execute(q, self.lease), 1)
        self.assertEqual([j["state"] for j in q.jobs.values()], ["failed", "completed"])
        self.assertEqual(self.probe.call_count, 2)
        self.assertNotIn("comparison", q.jobs["pr-1"]["attempts"][0])

    def test_gpu_consecutive_recoveries_are_findings_by_default(self):
        self.gpu_fixture()
        self.mode["pr-1", "A1-retry1"] = "reset"
        self.mode["pr-2", "A1"] = "reset"
        q = state.create(self.config({"pr": 1}, {"pr": 2}, EXPLICIT))
        self.assertEqual(execute.execute(q, self.lease), 1)
        self.assertEqual(
            [j["state"] for j in state.Queue().jobs.values()], ["failed", "completed", "completed"]
        )
        self.assertEqual(self.probe.call_count, 3)
        data = json.loads((q.folder / "results.json").read_text())
        self.assertEqual([ev["side"] for ev in data["jobs"]["pr-1"]["gpu_events"]], ["B", "A"])
        for side in "AB":
            self.assertEqual(data["gpu_by_arm"]["pr-1"][side], {"faults": 1, "attempts": 1, "passed": 1})
        self.assertEqual(data["gpu_by_arm"]["pr-2"]["A"]["passed"], 1)
        self.assertEqual(data["gpu_by_arm"]["pr-2"]["B"]["faults"], 0)
        self.assertIn("A · GPU faults 1", (q.folder / "summary.md").read_text())

    def test_gpu_circuit_across_experiments(self):
        self.gpu_fixture()
        self.mode["pr-2", "A1"] = "reset"
        q = state.create(self.config({"pr": 1}, {"pr": 2}, EXPLICIT, gpu_recovery={"consecutive_limit": 2}))
        with self.assertRaisesRegex(state.Halt, "circuit breaker"):
            execute.execute(q, self.lease)
        self.assertEqual(q.display_state("flags"), "not reached")
        with self.assertRaisesRegex(state.Halt, "unresolved"):
            execute.execute(state.Queue(), self.lease)
        self.assertEqual(self.probe.call_count, 1)

    def test_gpu_unverified(self):
        self.gpu_fixture()
        for mode, result in (
            ("reset-busy", {}),
            ("reset", {"probe_visible": False, "count": 0}),
            ("reset", {"probe_visible": True, "count": 1}),
        ):
            self.mode["pr-1", "B2"] = mode
            self.kernel.return_value = result
            q = state.create(self.config({"pr": 1}, {"pr": 2}))
            with self.assertRaises(state.Halt):
                execute.execute(q, self.lease)
            self.assertEqual(q.display_state("pr-2"), "not reached")
        self.assertEqual(self.probe.call_count, 2)

    def test_gpu_invalid_abort_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "run-meta.json").write_text("[]")
            with self.assertRaisesRegex(state.Halt, "cannot verify GPU"):
                execute.gpu.confirmation({"path": tmp})

    def test_gpu_log_positive_control(self):
        rows = [
            {"eventMessage": "prbench-metal4-ok-abc", "senderImagePath": "/usr/bin/log"},
            {"finished": 1, "count": 1},
        ]
        with patch("prbench.gpu.subprocess.run") as run:
            run.return_value.stderr = ""
            run.return_value.stdout = json.dumps(rows[0])
            with self.assertRaisesRegex(state.Halt, "incomplete GPU log"):
                execute.gpu.kernel(time.time(), "abc")
            run.return_value.stdout = "\n".join(map(json.dumps, rows))
            self.assertFalse(execute.gpu.kernel(time.time(), "abc")["probe_visible"])
            rows[0]["senderImagePath"] = "/private/probe/prbench.so"
            run.return_value.stdout = "\n".join(map(json.dumps, rows))
            self.assertTrue(execute.gpu.kernel(time.time(), "abc")["probe_visible"])

    def test_interrupted_gpu_recovery(self):
        self.gpu_fixture()
        q = state.create(self.config({"pr": 1}, gpu_recovery={"cooldown_seconds": 140}))

        def interrupt(obj, n):
            if n == 140:
                raise KeyboardInterrupt

        with patch.object(live.Live, "cooldown", interrupt), self.assertRaises(KeyboardInterrupt):
            execute.execute(q, self.lease)
        self.assertEqual(q.jobs["pr-1"]["gpu_events"][0]["status"], "pending")
        self.mode.clear()
        q = state.Queue()
        self.assertEqual(execute.execute(q, self.lease), 0)
        self.assertEqual(
            [v["status"] for v in q.jobs["pr-1"]["gpu_events"][0]["validation"]], ["interrupted", "passed"]
        )
        self.assertEqual(self.calls.count("A-prep1"), 1)
        self.assertEqual(self.calls.count("B-build"), 1)
        self.assertEqual(self.probe.call_count, 1)

    def test_bad_checkpoint_one_arm(self):
        self.mode["B1"] = "stop"
        q = state.create(self.config({"pr": 1}))
        with self.assertRaises(KeyboardInterrupt):
            execute.execute(q, self.lease)
        arm = execute.materialize(q.spec["experiments"][0], 1)["arms"]["B"]
        next(Path(arm["cache"]).rglob("*.metallib")).write_text("changed")
        self.mode.clear()
        q = state.Queue()
        self.assertEqual(execute.execute(q, self.lease), 0)
        self.assertEqual(self.calls.count("A-prep1"), 1)
        self.assertEqual(self.calls.count("B-prep1"), 2)
        self.assertEqual(self.calls.count("B-build"), 1)
        self.assertIn("B invalidated cache", (q.folder / "pr-1-results.md").read_text())

    def test_bad_checkpoint_build(self):
        self.mode["B1"] = "stop"
        q = state.create(self.config({"pr": 1}))
        with self.assertRaises(KeyboardInterrupt):
            execute.execute(q, self.lease)
        arm = execute.materialize(q.spec["experiments"][0], 1)["arms"]["A"]
        (Path(arm["tree"]) / "target/metal/gpu-family").write_text("changed")
        self.mode.clear()
        self.assertEqual(execute.execute(state.Queue(), self.lease), 0)
        self.assertEqual(self.calls.count("A-build"), 2)
        self.assertEqual(self.calls.count("B-build"), 1)
        self.assertEqual(self.calls.count("A-prep1"), 1)

    def test_missing_checkpoint_build(self):
        self.mode["B1"] = "stop"
        q = state.create(self.config({"pr": 1}))
        with self.assertRaises(KeyboardInterrupt):
            execute.execute(q, self.lease)
        arm = execute.materialize(q.spec["experiments"][0], 1)["arms"]["B"]
        (Path(arm["tree"]) / "target/x86_64-pc-windows-gnullvm/release/winmac.exe").unlink()
        self.mode.clear()
        self.assertEqual(execute.execute(state.Queue(), self.lease), 0)
        self.assertEqual(self.calls.count("B-build"), 2)
        self.assertEqual(self.calls.count("A-build"), 1)
        self.assertEqual(self.calls.count("B-prep1"), 1)

    def test_checkpoint_ownership(self):
        self.mode["B1"] = "stop"
        q = state.create(self.config({"pr": 1}))
        with self.assertRaises(KeyboardInterrupt):
            execute.execute(q, self.lease)
        arm = execute.materialize(q.spec["experiments"][0], 1)["arms"]["B"]
        (Path(arm["cache"]) / ".pr-bench-owner").write_text("foreign")
        self.mode.clear()
        with self.assertRaisesRegex(state.Halt, "ownership"):
            execute.execute(state.Queue(), self.lease)
        self.assertEqual(self.calls.count("A1"), 1)

    def test_cold_score_revalidates_one_arm(self):
        self.mode["B1"] = "cold"
        q = state.create(self.config({"pr": 1}))
        self.assertEqual(execute.execute(q, self.lease), 0)
        self.assertIn("B-prep2", self.calls)
        self.assertNotIn("A-prep2", self.calls)
        attempt = q.jobs["pr-1"]["attempts"][0]
        self.assertTrue(next(r for r in attempt["runs"] if r["label"] == "B-prep2")["reuse_offline"])
        self.assertTrue(attempt["runs"][2]["superseded"])

    def test_gpu_policy(self):
        for bad in (
            {"enabled": 1},
            {"retries": 2},
            {"cooldown_seconds": 0},
            {"consecutive_limit": 6},
            {"consecutive_limit": -1},
            {"consecutive_limit": False},
            {"typo": True},
        ):
            with self.assertRaises(ValueError):
                self.config(EXPLICIT, gpu_recovery=bad)
        self.gpu_fixture()
        q = state.create(self.config({"pr": 1}, gpu_recovery={"enabled": False}))
        with self.assertRaisesRegex(state.Halt, "disabled"):
            execute.execute(q, self.lease)
        self.probe.assert_not_called()

    def test_retry_after_interrupted_warmup(self):
        self.mode["B-prep1"] = "stop"
        q = state.create(self.config({"pr": 1}))
        with self.assertRaises(KeyboardInterrupt):
            execute.execute(q, self.lease)
        self.mode.clear()
        self.assertEqual(execute.execute(state.Queue(), self.lease), 0)
        self.assertEqual(self.calls.count("A-prep1"), 1)
        self.assertEqual(self.calls.count("B-prep1"), 2)
        self.assertEqual(self.calls.count("B-build"), 1)

    def test_gpu_probe_failure_stops_and_preserves(self):
        self.gpu_fixture()
        self.probe.side_effect = state.Halt("GPU readback failed")
        q = state.create(self.config({"pr": 1}, {"pr": 2}))
        with self.assertRaisesRegex(state.Halt, "GPU readback failed"):
            execute.execute(q, self.lease)
        q = state.Queue()
        self.assertTrue(q.jobs["pr-1"]["checkpoint"]["arms"]["A"]["ready"])
        self.assertEqual(q.display_state("pr-2"), "not reached")
        self.assertNotIn("A1-retry1", self.calls)

    def test_current_recovery_audit_does_not_change_lock(self):
        self.gpu_fixture()
        self.probe.side_effect = state.Halt("GPU readback failed")
        q = state.create(self.config({"pr": 1}))
        lock = q.folder / "plan.lock.json"
        original = lock.read_bytes()
        with self.assertRaises(state.Halt):
            execute.execute(q, self.lease)

        q = state.Queue()
        from prbench import recovery

        recovery.authorize(q, "pr-1", self.lease, True)
        self.assertEqual(state.Queue().jobs["pr-1"]["state"], "failed")
        self.assertEqual(lock.read_bytes(), original)
        self.mode.clear()
        self.probe.side_effect = lambda live, arm, root, event: event.update(token="test", readback=True)
        recovery.authorize(q, "pr-1", self.lease, False)
        self.assertEqual(execute.execute(state.Queue(), self.lease), 0)
        self.assertEqual(lock.read_bytes(), original)

    def test_rejections(self):
        for label, mode in [("A-build", "fail"), ("A1", "incomplete"), ("A1", "fail")]:
            self.mode = {label: mode}
            q = state.create(self.config(EXPLICIT))
            execute.execute(q, self.lease)
            self.assertEqual(q.jobs["flags"]["state"], "failed")
        self.mode.clear()
        execute.execute(q, self.lease, "flags")
        self.assertEqual(q.jobs["flags"]["state"], "completed")

    def test_cleanup_display(self):
        q = state.create(self.config(EXPLICIT))
        e = q.spec["experiments"][0]
        arm = execute.materialize(e, 1)["arms"]["A"]
        resources.prepare(q, arm)
        cache = Path(arm["cache"])
        with patch.object(resources, "out", return_value="2621440 dir"):
            records = resources.clean(q, e, 1, dry=True)
            self.assertTrue(cache.is_dir())
            self.assertIn(
                "Would remove · A cache · 2.50 GiB allocated (du) · 32 B logical", self.output.getvalue()
            )
            self.assertEqual(next(r for r in records if r["resource"] == "cache")["KiB"], 2621440)
            resources.clean(q, e, 1)
            self.assertIn("Removing · A cache · 2.50 GiB allocated (du)", self.output.getvalue())

    def test_boundary(self):
        q = state.create(self.config(EXPLICIT))
        e = q.spec["experiments"][0]
        a = execute.materialize(e, 1)["arms"]["A"]
        resources.prepare(q, a)
        resources.clean(q, e, 1, dry=True)
        cache = Path(a["cache"])
        cache.rename(cache.with_name("old"))
        cache.symlink_to(self.repo)
        with self.assertRaises(ValueError):
            resources.clean(q, e, 1)
        self.assertTrue((self.repo / "base").is_file())

    def test_exclusive(self):
        with self.assertRaises(state.Halt), state.exclusive():
            self.fail("second owner")

    def test_resume_after_final_measurement(self):
        q = state.create(self.config(EXPLICIT))
        with (
            patch("prbench.execute.analyze", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            execute.execute(q, self.lease)
        before = self.calls[:]
        q = state.Queue()
        execute.execute(q, self.lease)
        self.assertEqual(before, self.calls)
        self.assertEqual(q.jobs["flags"]["state"], "completed")

    def test_pipeline_wait(self):
        q = state.create(self.config(EXPLICIT, {"pr": 1}))
        self.mode["flags", "A-prep1"] = "pipeline_quiet_timeout"
        execute.execute(q, self.lease)
        self.assertEqual([j["state"] for j in q.jobs.values()], ["completed", "completed"])
        attempt = q.jobs["flags"]["attempts"][0]
        self.assertEqual(attempt["retries"], {"cold-A": 1})
        self.assertEqual([w["seconds"] for w in attempt["runs"][1]["pipeline_waits"]], [14, 5, 14, 5])
        self.assertIn("Pipeline waits", (q.folder / "flags-results.md").read_text())
        self.assertEqual(attempt["mods"]["quiet"], live.digest(self.base / "preparation.dll"))
        self.assertTrue(all("pipeline_waits" not in r for r in attempt["runs"] if not r["warm"]))

    def test_pipeline_wait_fails_closed(self):
        q = state.create(self.config({"pr": 1}, {"pr": 2}, EXPLICIT, retries={"cold": 1}))
        self.mode["pr-1", "A-prep1"] = "pipeline_log_unavailable"
        self.mode["pr-2", "A-prep1"] = "no-wait"
        for i in (1, 2):
            self.mode["flags", f"A-prep{i}"] = "pipeline_quiet_timeout"
        execute.execute(q, self.lease)
        self.assertEqual([j["state"] for j in q.jobs.values()], ["failed"] * 3)
        self.assertEqual([len(j["attempts"][0]["runs"]) for j in q.jobs.values()], [1, 1, 2])
        self.assertNotIn("A1", self.calls)

    def test_private_title_data_and_cleanup(self):
        old = "[picture]\nframe_rate=30\npresent_filter=linear\nmotion_blur=on\nfirst_person=on\n[controls]\nmouse_speed=2\nframe_rate=25 # duplicate\n"
        (self.title / "settings.ini").write_text(old)
        for name in ("saves", "storage", "temp"):
            (self.title / name).mkdir()
            (self.title / name / "file").write_text(name)
        (self.title / "crashes.log").write_text("daily")
        q = state.create(self.config(EXPLICIT))
        e = execute.materialize(q.spec["experiments"][0], 1)
        Path(e["raw"]).mkdir(parents=True)
        copies = []
        for arm in e["arms"].values():
            resources.prepare(q, arm)
            root = Path(arm["tree"]).parent / "data"
            self.assertEqual(arm["env"]["WINMAC_DATA_DIR"], title_data.windows(root))
            copy = root / paths.machine.title_id
            copies.append(copy)
            ini = (copy / "settings.ini").read_text()
            for key in ("frame_rate", "present_filter", "first_person"):
                self.assertNotIn(key, ini)
            self.assertIn("motion_blur = off", ini)
            self.assertIn("mouse_speed=2", ini)
            self.assertEqual((copy / "storage/file").read_text(), "storage")
            self.assertFalse((copy / "temp").exists())
            self.assertFalse((copy / "crashes.log").exists())
        (copies[0] / "saves/file").write_text("changed")
        (copies[0] / "crashes.log").write_text("private")
        with self.assertRaisesRegex(state.Halt, "drifted"):
            title_data.verify(e["arms"]["A"], copies[0].parent)
        self.assertEqual((copies[1] / "saves/file").read_text(), "saves")
        resources.clean(q, e, 1, dry=True)
        self.assertTrue(copies[0].exists())
        resources.clean(q, e, 1)
        self.assertFalse(any(p.exists() for p in copies))
        self.assertEqual((Path(e["raw"]) / "A-crashes.log").read_text(), "private")
        self.assertEqual((self.title / "settings.ini").read_text(), old)
        self.assertEqual((self.title / "saves/file").read_text(), "saves")
        self.assertEqual((self.title / "crashes.log").read_text(), "daily")

    def test_title_data_drift_precedes_compilers(self):
        q = state.create(self.config(EXPLICIT))
        (self.title / "settings.ini").write_text("frame_rate=30")
        with self.assertRaisesRegex(state.Halt, "changed since planning"):
            execute.execute(q, self.lease)
        self.assertFalse(self.calls)

    def test_reject_linked_saves(self):
        (self.title / "saves").symlink_to(self.repo)
        with self.assertRaisesRegex(state.Halt, "unsafe title data"):
            state.create(self.config(EXPLICIT))
        self.assertFalse(self.calls)

    def test_saved_picture_precedence(self):
        settings = (
            "frame_rate=30\nmotion_blur=off\nframe_generation=off\nupscaler=spatial\nframe_counter=on\n"
        )
        env = {"WINMAC_METAL_FPS_OVERLAY": "0", "WINMAC_METALFX_FG": "1", "WINMAC_UPSCALER": "metalfx"}
        data, changes = title_data.settings(settings, "explicit", env)
        self.assertEqual(data, b"frame_rate=30\nmotion_blur=off\n")
        self.assertEqual(set(changes), {"frame_counter", "frame_generation", "upscaler"})
        data, _ = title_data.settings(
            settings, "series-x", env | {"WINMAC_MOTION_BLUR": "1", "WINMAC_FRAME_RATE": "60"}
        )
        self.assertNotIn(b"motion_blur", data)
        self.assertNotIn(b"frame_rate", data)
        for invalid in (
            {"WINMAC_SETTINGS_MENU": "0"},
            {"WINMAC_FRAME_RATE": "241"},
            {"WINMAC_DATA_DIR": "Z:\\daily"},
        ):
            with self.assertRaises(ValueError):
                self.config(EXPLICIT, env=invalid)

    def test_reject_shared_settings_and_capped_warmup(self):
        q = state.create(self.config(EXPLICIT, {"pr": 1}))
        self.mode["flags", "A-prep1"] = "warm-cap"
        self.mode["pr-1", "A-prep1"] = "shared-settings"
        execute.execute(q, self.lease)
        self.assertIn("warmup FPS cap mismatch", q.jobs["flags"]["attempts"][0]["error"])
        self.assertIn("private settings path", q.jobs["pr-1"]["attempts"][0]["error"])
        self.assertNotIn("A1", self.calls)

    def test_actual_settings(self):
        q = state.create(self.config(EXPLICIT, {"pr": 1}, drawable="3440x1876"))
        self.mode["flags", "A-prep1"] = "ansi"
        self.mode["pr-1", "A-prep1"] = "wrong-settings"
        execute.execute(q, self.lease)
        self.assertEqual(q.jobs["flags"]["state"], "completed")
        error = q.jobs["pr-1"]["attempts"][0]["error"]
        for evidence in ("30", "120", "3440x1876", "4484x2464"):
            self.assertIn(evidence, error)

    def test_required_compiler_evidence_blocks_scoring(self):
        q = state.create(self.config(EXPLICIT, {"pr": 1}))
        self.mode["flags", "A-prep1"] = "compiler-drift"
        self.mode["pr-1", "A-prep1"] = "no-compiler"
        execute.execute(q, self.lease)
        self.assertIn("Metal compiler mismatch", q.jobs["flags"]["attempts"][0]["error"])
        self.assertIn("missing Metal archive read evidence", q.jobs["pr-1"]["attempts"][0]["error"])
        self.assertNotIn("A1", self.calls)

    def test_preset_workload_controls_compiler_and_geometry(self):
        path = self.repo / "tools/macos/sets/setup.txt"
        path.parent.mkdir(parents=True)
        path.write_text("WINMAC_METAL_MTL4_COMPILER=1\nWINMAC_OUTPUT=1920x1080\n")
        git(self.repo, "add", str(path))
        base = self.commit("preset-base")
        path.write_text("WINMAC_METAL_MTL4_COMPILER=1\nWINMAC_OUTPUT=2560x1440\n")
        git(self.repo, "add", str(path))
        candidate = self.commit("preset-candidate")
        rows = self.config(
            EXPLICIT | {"baseline": {"revision": base}, "candidate": {"revision": candidate}},
            profile="explicit",
            env={"WINMAC_SET": "setup"},
        )
        q = state.create(rows)
        a = q.spec["experiments"][0]["arms"]["A"]
        self.assertNotIn("WINMAC_METAL_MTL4_COMPILER", a["env"])
        self.assertEqual(a["workload"]["WINMAC_METAL_MTL4_COMPILER"], "1")
        self.mode["A-prep1"] = "compiler-drift"
        execute.execute(q, self.lease)
        self.assertIn("Metal compiler mismatch", q.jobs["flags"]["attempts"][0]["error"])
        self.assertNotIn("A1", self.calls)
        self.mode.clear()
        q = state.create(rows)
        self.assertEqual(execute.execute(q, self.lease, approve=lambda: q.accept_deviations(self.lease)), 0)
        self.assertTrue(q.deviations_accepted)
        attempt = q.jobs["flags"]["attempts"][-1]
        self.assertEqual(attempt["geometry"]["A"]["output"], "1920x1080")
        self.assertEqual(attempt["geometry"]["B"]["output"], "2560x1440")

    def test_implicit_metal_backend_drift_rejects_scored_launch(self):
        q = state.create(self.config(EXPLICIT, profile="explicit", env={"WINMAC_OUTPUT": "1920x1080"}))
        self.mode["A1"] = "command-drift"
        execute.execute(q, self.lease)
        self.assertIn("scored Metal workload changed", q.jobs["flags"]["attempts"][0]["error"])
        self.assertNotIn("B1", self.calls)

    def test_undeclared_metal_difference_blocks_both_arms_before_scoring(self):
        for drift in ("compiler-drift", "command-drift"):
            with self.subTest(drift=drift):
                self.calls.clear()
                q = state.create(
                    self.config(EXPLICIT, profile="explicit", env={"WINMAC_OUTPUT": "1920x1080"})
                )
                self.mode["B-prep1"] = drift
                execute.execute(q, self.lease)
                self.assertIn(
                    "undeclared A/B Metal workload difference", q.jobs["flags"]["attempts"][0]["error"]
                )
                self.assertNotIn("A1", self.calls)

    def test_declared_metal_difference_passes_cross_arm_check(self):
        explicit = EXPLICIT | {"candidate": {"revision": "main", "env": {"WINMAC_METAL_MTL4_COMPILER": "0"}}}
        q = state.create(self.config(explicit))
        for label in ("B-prep1", "B1", "B2"):
            self.mode[label] = "compiler-drift"
        self.assertEqual(execute.execute(q, self.lease), 0)
        self.assertEqual(q.jobs["flags"]["state"], "completed")

    def test_retained_warmup_backend_is_rechecked(self):
        q = state.create(self.config(EXPLICIT))
        self.mode["B-prep1"] = "stop"
        with self.assertRaises(KeyboardInterrupt):
            execute.execute(q, self.lease)
        prep = q.jobs["flags"]["checkpoint"]["arms"]["A"]["warmup"]
        log = Path(prep) / "warmup-1/winmac.log"
        log.write_text(log.read_text().replace("Metal 4 command path active", "marker removed"))
        self.mode.clear()
        with self.assertRaisesRegex(state.Halt, "warmup Metal command backend mismatch"):
            execute.execute(q, self.lease)
        self.assertNotIn("A1", self.calls)

    def test_artifact_change(self):
        q = state.create(self.config(EXPLICIT))
        self.mode["A-prep1"] = "relink"
        execute.execute(q, self.lease)
        a = q.jobs["flags"]["attempts"][0]
        self.assertIn("winmac.exe", a["error"])
        changes = list(a["runs"][0]["artifact_changes"].values())
        self.assertNotEqual(changes[0]["expected"], changes[0]["observed"])
        self.assertNotIn("A1", self.calls)

    def test_pipeline_settings(self):
        for quiet, timeout in ((True, 90), (61, 90), (5, 14), (20, 20), (0, 90), (5, 121)):
            with self.assertRaises(ValueError):
                self.config(EXPLICIT, pipeline_quiet_seconds=quiet, pipeline_timeout_seconds=timeout)

    def test_isolated_native_compilation_and_verified_reuse(self):
        script = self.base / "compiler.bash"
        script.write_text(
            "if [[ $1 == native ]]; then\n"
            '  dest="$CARGO_TARGET_DIR/native-src/target/release"\n'
            '  mkdir -p "$dest"\n'
            '  echo "$2" > "$dest/winmac"\n'
            '  chmod +x "$dest/winmac"\n'
            "fi\n"
        )
        with (
            patch("prbench.plan.build_jobs", return_value=5),
            patch("prbench.builds.native_executable", return_value=True),
            patch("prbench.builds.COMPILE", script),
            patch("prbench.live.thermal", return_value=0),
        ):
            q = state.create(self.config({"pr": 1}))
            execute.execute(q, self.lease)
        job = q.jobs["pr-1"]
        self.assertEqual(job["state"], "completed")
        attempt = job["attempts"][0]
        self.assertEqual(set(attempt["compilers"]), {"A", "B", "A-native", "B-native"})
        for k in "AB":
            self.assertIn(attempt["compilers"][k + "-native"]["sha256"], attempt["builds"][k].values())
        self.assertEqual(len(attempt["runs"]), 6)

    def test_parallel_failure_then_full_sequence(self):
        script = self.base / "compiler.bash"
        script.write_text(
            'case "$PWD" in */pr-1/*/B/tree) exit 17;; esac\n'
            'touch "$CARGO_TARGET_DIR/compiled"\n'
            'if [[ $1 == native ]]; then dest="$CARGO_TARGET_DIR/native-src/target/release/winmac"; '
            'mkdir -p "$(dirname "$dest")"; cp "$0" "$dest"; chmod +x "$dest"; fi\n'
        )
        with (
            patch("prbench.plan.build_jobs", return_value=9),
            patch("prbench.builds.native_executable", return_value=True),
            patch("prbench.builds.COMPILE", script),
            patch("prbench.live.thermal", return_value=0),
        ):
            q = state.create(self.config({"pr": 1}, EXPLICIT, threshold_percent=3))
            original = live.Live.build

            def verify_pair(obj, e, *args, **kwargs):
                for a in e["arms"].values():
                    self.assertTrue((Path(a["tree"]) / "target/compiled").exists())
                return original(obj, e, *args, **kwargs)

            with patch.object(live.Live, "build", verify_pair):
                execute.execute(q, self.lease)
        self.assertEqual([j["state"] for j in q.jobs.values()], ["failed", "completed"])
        attempt = q.jobs["pr-1"]["attempts"][0]
        self.assertEqual(attempt["failures"][0]["arm"], "B")
        self.assertEqual(attempt["failures"][0]["exit"], 17)
        self.assertEqual(attempt["runs"], [])
        self.assertEqual(self.calls, ["A-build", "B-build", "A-prep1", "B-prep1", "A1", "B1", "B2", "A2"])
        self.assertIn("B-cargo.log", (q.folder / "pr-1-results.md").read_text())

    def test_continue_after_build_error(self):
        q = state.create(self.config({"pr": 1}, EXPLICIT))
        self.mode["A-build"] = "fail"
        original = live.Live.build

        def once(obj, e, *args, **kwargs):
            if e["id"] == "flags":
                self.mode.clear()
            return original(obj, e, *args, **kwargs)

        with patch.object(live.Live, "build", once):
            execute.execute(q, self.lease)
        self.assertEqual([j["state"] for j in q.jobs.values()], ["failed", "completed"])

    def test_retained_builds(self):
        q = state.create(self.config(EXPLICIT, cleanup={"build_artifacts": False}))
        e = q.spec["experiments"][0]
        a = execute.materialize(e, 1)["arms"]["A"]
        resources.prepare(q, a)
        tree = Path(a["tree"])
        (tree / "target" / "keep").touch()
        resources.clean(q, e, 1)
        self.assertFalse(tree.exists())
        self.assertTrue((tree.parent / "retained" / "keep").is_file())

    def test_thresholds(self):
        from prbench.report import analyze

        for values, expected in [
            ([30, 31, 31, 30], "Improvement"),
            ([30, 29, 29, 30], "Regression"),
            ([30, 30.1, 30.1, 30], "No measurable difference"),
            ([30, 29, 35, 30], "Inconclusive"),
        ]:
            order = ["A1", "B1", "B2", "A2"]
            runs = [
                {
                    "label": k,
                    "overall": {"fps_mean": v},
                    "zones": {},
                    "checks": [],
                    "warm": False,
                    "valid": True,
                }
                for k, v in zip(order, values)
            ]
            self.assertEqual(analyze({"order": order, "threshold": 3}, {"runs": runs}), expected)

    def test_external_runner_and_teardown(self):
        from prbench.live import OWNER

        self.assertRegex("python3 /fixture/run-bench-mac.py --track downtown", OWNER)
        self.assertRegex("/lab/wineserver", OWNER)
        self.assertNotRegex("python3 /lab/winmac-pr-bench status", OWNER)
        q = state.create(self.config(EXPLICIT, {"pr": 2}))
        with (
            patch("prbench.execute.idle", side_effect=[None, state.Halt("teardown")]),
            self.assertRaises(state.Halt),
        ):
            execute.execute(q, self.lease)
        self.assertEqual(q.jobs["pr-2"]["state"], "pending")
        self.assertTrue(Path(q.jobs["flags"]["attempts"][0]["raw"]).is_dir())

    def test_cache_refresh_and_queue_isolation(self):
        q = state.create(self.config(EXPLICIT))
        first = q.spec["experiments"][0]
        store = Path(first["arms"]["A"]["store"])
        self.assertEqual(git(store, "rev-parse", "--is-bare-repository"), "true")
        new_head = self.commit("next")
        other = state.create(self.config(EXPLICIT))
        self.assertEqual(other.spec["experiments"][0]["arms"]["A"]["revision"], new_head)
        self.assertEqual(other.spec["experiments"][0]["arms"]["B"]["store"], str(store))
        self.assertEqual(git(store, "rev-parse", "refs/pins/" + self.main), self.main)
        q.save("flags", "interrupted")
        self.assertEqual(state.Queue().jobs["flags"]["state"], "pending")
        self.assertEqual(state.Queue(q.folder.name).jobs["flags"]["state"], "interrupted")
        e = execute.materialize(first, 1)
        for arm in e["arms"].values():
            resources.prepare(q, arm)
            self.assertEqual(git(arm["tree"], "rev-parse", "HEAD"), self.main)
            self.assertEqual(git(arm["tree"], "branch", "--show-current"), "")
        self.assertNotEqual(e["arms"]["A"]["tree"], e["arms"]["B"]["tree"])
        resources.clean(q, first, 1)
        self.assertEqual(git(store, "worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), new_head)

    def test_separate_stores_and_abbreviation(self):
        git(self.repo, "tag", "fixture", self.one)
        q = state.create(
            self.config(
                EXPLICIT,
                {
                    "id": "tag",
                    "repository": "other/WinMac",
                    "baseline": {"revision": "fixture"},
                    "candidate": {"revision": self.two[:10]},
                },
            )
        )
        a, b = [r["arms"] for r in q.spec["experiments"]]
        self.assertNotEqual(a["A"]["store"], b["A"]["store"])
        self.assertEqual([b[k]["revision"] for k in "AB"], [self.one, self.two])

    def test_data_root(self):
        with patch.dict(os.environ, {"WINMAC_PR_BENCH_CONFIG": "relative"}), self.assertRaises(ValueError):
            paths.load_machine()
        with patch.object(paths, "machine", paths.Machine(application_dir=self.base / "different")):
            self.assertFalse(state.has_queue())
            with self.assertRaises(state.Halt), state.exclusive():
                self.fail("changing the data root must not bypass the prefix lease")

    def test_profiles(self):
        profile = {
            "extends": "series-s",
            "drawable": "2560x1440",
            "env": {"WINMAC_FRAME_RATE": "100", "WINMAC_METAL_DISPLAY_SYNC": "1"},
        }
        item = EXPLICIT | {
            "env": {"WINMAC_FRAME_RATE": "75"},
            "candidate": {"revision": "main", "fg": True, "env": {"WINMAC_FRAME_RATE": "60"}},
        }
        doc = {
            "version": 1,
            "profiles": {"custom": profile},
            "defaults": {"profile": "custom", "env": {"WINMAC_FRAME_RATE": "90"}},
            "experiments": [item],
        }
        q = state.create(load(json.dumps(doc)))
        e = q.spec["experiments"][0]
        self.assertEqual(e["drawable"], "2560x1440")
        self.assertIsNone(e["threshold"])
        for k, cap, fg in (("A", "75", "0"), ("B", "60", "1")):
            env = e["arms"][k]["env"]
            self.assertEqual(env["WINMAC_CONSOLE"], "series-s")
            self.assertEqual(env["WINMAC_FRAME_RATE"], cap)
            self.assertEqual(env["WINMAC_METALFX_FG"], fg)
            self.assertEqual(env["WINMAC_METAL_DISPLAY_SYNC"], "1")
            self.assertNotIn("WINMAC_RAY_QUERIES", env)
        execute.execute(q, self.lease)
        self.assertEqual(q.jobs["flags"]["result"], "Inconclusive")
        self.assertIn("5.00", (q.folder / "summary.md").read_text())
        for invalid in [
            {"extends": "bad"},
            {"drawabl": "x"},
            {"fg": "1"},
            {"env": {"WINMAC_CACHE_DIR": "/"}},
        ]:
            with self.assertRaises(ValueError):
                load(json.dumps(doc | {"profiles": {"custom": invalid}}))
        for extra in (
            {"profile": "unknown"},
            {"drawable": "1280"},
            {"threshold_percent": 0},
            {"fg": True, "env": {"WINMAC_METALFX_FG": "0"}},
        ):
            with self.assertRaises(ValueError):
                self.config(EXPLICIT | extra)

    def test_explicit_workload(self):
        env = {
            "WINMAC_CONSOLE": "series-s",
            "WINMAC_METALFX_FG": "1",
            "WINMAC_OUTPUT": "2560x1440",
            "WINMAC_RENDER_SIZE": "1280x720",
            "WINMAC_METAL_DRAWABLE": "3840x2160",
            "WINMAC_METAL_DISPLAY_SYNC": "1",
            "RAYS": "1",
        }
        q = state.create(self.config(EXPLICIT, profile="explicit", env=env, threshold_percent=4))
        e = q.spec["experiments"][0]
        self.assertEqual(e["drawable"], "3840x2160")
        self.assertIn("Operator", e["threshold_origin"])
        for arm in e["arms"].values():
            self.assertTrue(env.items() <= arm["env"].items())
        execute.execute(q, self.lease)
        self.assertEqual(q.jobs["flags"]["result"], "Improvement")

    def test_geometry_drift(self):
        for bad in ("B-prep1", "B2"):
            self.mode = {bad: "drift"}
            q = state.create(self.config(EXPLICIT, profile="series-s"))
            execute.execute(q, self.lease)
            a = q.jobs["flags"]["attempts"][0]
            self.assertEqual(a["result"], "Failed")
            self.assertIn("drawable changed", a["error"])
            self.assertFalse(a["runs"][-1]["valid"])
            self.assertIn(f"[{bad}]", (q.folder / "flags-results.md").read_text())
        self.mode = {}
        q = state.create(self.config(EXPLICIT, profile="series-s", drawable="800x600"))
        execute.execute(q, self.lease)
        self.assertEqual(q.jobs["flags"]["state"], "failed")

    def test_track_and_display_are_explicit(self):
        path = self.base / "custom.toml"
        path.write_text('zone = "custom"\nseconds = 20\n')
        q = state.create(
            load(json.dumps({"version": 1, "experiments": [EXPLICIT | {"track": "custom.toml"}]}), self.base)
        )
        e = q.spec["experiments"][0]
        self.assertEqual(e["passes"], [{"seconds": 20, "zone": "custom"}])
        self.assertIsNone(e["threshold"])
        self.assertIsNone(e["drawable"])

    def test_unpublished_arm(self):
        local = self.base / "working copy"
        git(self.repo, "worktree", "add", "-q", "-b", "private", local, "main")
        (local / "private").touch()
        git(local, "add", "private")
        git(local, "commit", "-qm", "unpublished")
        sha = git(local, "rev-parse", "HEAD")
        (local / "untracked").touch()
        doc = {
            "version": 1,
            "defaults": {"threshold_percent": 3},
            "experiments": [
                EXPLICIT
                | {
                    "baseline": {"revision": self.main},
                    "candidate": {"source_repo": "./working copy", "revision": sha[:9]},
                }
            ],
        }
        rows = load(json.dumps(doc), self.base)
        q = state.create(rows)
        e = q.spec["experiments"][0]
        a, b = e["arms"].values()
        self.assertEqual(b["revision"], sha)
        self.assertNotEqual(a["store"], b["store"])
        self.assertEqual(git(local, "status", "--porcelain"), "?? untracked")
        self.assertEqual(git(local, "branch", "--show-current"), "private")
        with patch("prbench.revisions.Resolver.fetch", side_effect=AssertionError("redundant fetch")):
            again = state.create(rows)
            self.assertEqual(again.spec["experiments"][0]["arms"]["B"]["store"], b["store"])
            both = state.create(
                self.config(
                    EXPLICIT | {"candidate": {"source_repo": str(local), "revision": "HEAD"}},
                    repository=str(self.repo),
                )
            )
            self.assertEqual(
                {arm["store"] for arm in both.spec["experiments"][0]["arms"].values()}, {b["store"]}
            )
        (local / "untracked").unlink()
        git(self.repo, "worktree", "remove", local)
        git(self.repo, "branch", "-D", "private")
        self.assertEqual(git(b["store"], "rev-parse", "refs/pins/" + sha), sha)
        self.assertFalse((Path(b["store"]) / "objects/info/alternates").exists())
        execute.execute(state.Queue(q.folder.name), self.lease)
        self.assertEqual(state.Queue(q.folder.name).jobs["flags"]["state"], "completed")

    def test_implicit_size_and_drift(self):
        from prbench.evidence import geometry

        q = state.create(self.config(EXPLICIT))
        e = q.spec["experiments"][0]
        self.assertEqual(e["arms"]["A"]["expected_internal"], "1472x828")
        log = "MetalFX temporal scaler 800x600 -> 1280x720 in the background\nMetalFX temporal scaler 1472x828 -> 2560x1440\ndrawable=3440x1876\nHDR mode: disabled"
        r = {"warm": True, "label": "A-prep1"}
        geometry(log, e["arms"]["A"]["env"], r)
        self.assertEqual(r["display"]["details"], ["HDR mode: disabled"])
        attempt = {}
        execute.verify_geometry(attempt, r, e)
        r.update(warm=False, label="B1")
        r["geometry"]["internal"] = "1400x820"
        with self.assertRaisesRegex(ValueError, "internal changed"):
            execute.verify_geometry(attempt, r, e)
        with self.assertRaisesRegex(ValueError, "changing drawable"):
            geometry(log + "\ndrawable=800x600", {}, r)

    def test_pacing_and_eta(self):
        from prbench.report import analyze
        from prbench.timing import estimate

        q = state.create(self.config(EXPLICIT, {"pr": 2}))
        e = q.spec["experiments"][0]
        self.assertIsNone(estimate(q.spec, q.jobs))
        execute.experiment(q, e, live.Live(q, self.lease), False)
        self.assertGreater(estimate(q.spec, q.jobs), 0)
        q.spec["experiments"][1]["profile"] = "series-s"
        self.assertIsNone(estimate(q.spec, q.jobs))
        a = q.jobs["flags"]["attempts"][0]
        for r in a["runs"]:
            r["overall"]["over_100ms"] = int(r["label"] == "B1")
            if r["label"] == "B1":
                r["overall"]["worst_ms_max"] = 240
        self.assertEqual(analyze(e, a), "Inconclusive")
        self.assertEqual(a["fps_result"], "Improvement")
        self.assertIn("pacing", a["reason"])
        self.assertEqual(a["comparison"]["overall"]["worst_ms_max"]["B"], 240)
        self.assertIn("more stalls over 100 ms", a["pacing_changes"])
        self.assertEqual(analyze(e | {"kind": "image-quality"}, a), "Inconclusive")

    def first_failure(self, label, mode, **opts):
        self.mode = {("pr-1", label): mode}
        return state.create(self.config({"pr": 1}, {"pr": 2}, **opts))

    def test_recoverable_failures_and_timeout(self):
        for mode in ("timeout", "startup", "shader", "incomplete"):
            with self.subTest(mode=mode):
                q = self.first_failure("B1", mode)
                self.assertEqual(execute.execute(q, self.lease), 1)
                a = q.jobs["pr-1"]["attempts"][0]
                self.assertEqual(a["result"], "Failed")
                self.assertNotIn("comparison", a)
                self.assertEqual([r["label"] for r in a["runs"] if r.get("valid") and not r["warm"]], ["A1"])
                f = a["failures"][0]
                self.assertEqual(
                    (f["arm"], f["classification"], f["health"]), ("B1", "recoverable", "passed")
                )
                self.assertEqual(f["cooldown_seconds"], 35)
                self.assertTrue(a["cleanup"])
                self.assertEqual(q.jobs["pr-2"]["state"], "completed")
                self.assertIn("continue", (q.folder / "summary.md").read_text())

    def test_retry_one_and_resume_after_completion(self):
        q = self.first_failure("B1", "cpu", retries={"cpu": 0})
        execute.execute(q, self.lease)
        self.assertEqual(q.jobs["pr-1"]["state"], "failed")
        self.assertNotIn("A1-retry1", self.calls)
        self.mode = {}
        before = self.calls[:]
        execute.execute(state.Queue(), self.lease)
        self.assertEqual(self.calls, before)
        execute.execute(state.Queue(), self.lease, "pr-1")
        self.assertEqual(self.calls[len(before) :].count("A1"), 1)
        self.assertNotIn("A-build", self.calls[len(before) :])
        self.assertNotIn("B-prep1", self.calls[len(before) :])
        self.assertEqual([len(j["attempts"]) for j in state.Queue().jobs.values()], [2, 1])
        later = state.create(self.config({"pr": 1}, {"pr": 2}))
        self.mode = {("pr-2", "A1"): "stop"}
        with self.assertRaises(KeyboardInterrupt):
            execute.execute(later, self.lease)
        self.mode.clear()
        execute.execute(state.Queue(), self.lease)
        self.assertEqual([len(j["attempts"]) for j in state.Queue().jobs.values()], [1, 2])

    def test_cpu_crash_during_validation_reuses_preparation(self):
        q = state.create(self.config(EXPLICIT))
        self.mode["A-prep1"] = "validation-cpu"
        with (
            patch("prbench.seeds.initialize", wraps=seeds.initialize) as initialize,
            patch.object(live.Live, "cooldown") as cooldown,
        ):
            self.assertEqual(execute.execute(q, self.lease), 0)
        self.assertEqual(
            self.calls, ["A-build", "B-build", "A-prep1", "A-prep2", "B-prep1", "A1", "B1", "B2", "A2"]
        )
        self.assertEqual([call.args[-1] for call in initialize.call_args_list], ["A", "B"])
        self.assertEqual([call.args for call in cooldown.call_args_list], [(35,)] * 7)
        a = state.Queue().jobs["flags"]["attempts"][0]
        self.assertEqual(a["retries"], {"cpu": 1})
        self.assertEqual(a["failures"][0]["health"], "passed")
        self.assertFalse(a["runs"][0]["valid"])
        self.assertTrue((Path(a["runs"][0]["path"]) / "winmac.log").exists())
        self.assertIn("CPU exception", (q.folder / "summary.md").read_text())

    def test_cpu_restart_and_exhaustion_across_phases(self):
        from prbench.report import measured

        q = state.create(self.config({"pr": 1}, {"pr": 2}))
        self.mode = {("pr-1", "A-prep1"): "cpu", ("pr-1", "B1"): "cpu", ("pr-2", "B2"): "cpu"}
        self.assertEqual(execute.execute(q, self.lease), 1)
        first, second = (j["attempts"][0] for j in q.jobs.values())
        self.assertEqual(first["retries"], {"cpu": 1})
        self.assertIn("exhausted", first["error"])
        self.assertNotIn("comparison", first)
        self.assertEqual(second["result"], "Improvement")
        self.assertEqual(second["retries"], {"cpu": 1})
        self.assertTrue(all(r["superseded"] for r in second["runs"][2:4]))
        self.assertEqual(
            [Path(r["path"]).name for r in measured(second)],
            ["A1-retry1", "B1-retry1", "B2-retry1", "A2-retry1"],
        )

    def test_cpu_retry_blocked_by_failed_health_check(self):
        q = self.first_failure("A-prep1", "cpu")
        with (
            patch("prbench.execute.idle", side_effect=[None, state.Halt("prefix occupied")]),
            self.assertRaisesRegex(state.Halt, "prefix occupied"),
        ):
            execute.execute(q, self.lease)
        self.assertNotIn("A-prep2", self.calls)
        self.assertEqual(q.display_state("pr-2"), "not reached")
        self.assertEqual(q.jobs["pr-1"]["attempts"][0]["failures"][0]["health"], "failed")

    def test_camera_restart(self):
        from prbench.report import measured

        q = self.first_failure("B1", "camera")
        execute.execute(q, self.lease)
        a = q.jobs["pr-1"]["attempts"][0]
        self.assertEqual(a["retries"], {"camera": 1})
        self.assertTrue(a["runs"][2]["superseded"])
        self.assertEqual(
            [Path(r["path"]).name for r in measured(a)], ["A1-retry1", "B1-retry1", "B2-retry1", "A2-retry1"]
        )
        self.assertEqual(a["result"], "Improvement")
        self.assertIn("B1-retry1/score.json", (q.folder / "pr-1-results.md").read_text())

    def test_retry_exhaustion(self):
        for modes, retries in (
            (["camera", "camera"], {}),
            (["cold", "cold", "cold"], {"cold": 2}),
            (["cold", "camera", "cold"], {"cold": 1}),
            (["cpu", "camera", "cpu"], {}),
            (["camera"], {"camera": 0}),
        ):
            with self.subTest(modes=modes):
                q = state.create(self.config({"pr": 1}, {"pr": 2}, retries=retries))
                self.mode = {("pr-1", f"A-prep{i}"): m for i, m in enumerate(modes, 1)}
                execute.execute(q, self.lease)
                a = q.jobs["pr-1"]["attempts"][0]
                self.assertEqual(len(a["runs"]), len(modes))
                self.assertEqual(a["result"], "Failed")
                self.assertIn("exhausted", a["error"])
                self.assertEqual(q.jobs["pr-2"]["state"], "completed")
        for bad in ({"cold": 5}, {"camera": 2}, {"cpu": 2}, {"cpu": True}, {"git": False}, {"all": 1}):
            with self.assertRaises(ValueError):
                self.config(EXPLICIT, retries=bad)

    def test_critical_evidence_stops_queue(self):
        for mode in ("unknown", "gpu", "gpu-count", "survivor"):
            with self.subTest(mode=mode):
                q = self.first_failure("A-prep1", mode)
                with self.assertRaises(state.Halt):
                    execute.execute(q, self.lease)
                a = q.jobs["pr-1"]["attempts"][0]
                self.assertEqual(a["failures"][-1]["classification"], "critical")
                self.assertNotIn("cleanup", a)
                self.assertEqual(state.Queue().display_state("pr-2"), "not reached")
                self.assertIn("not reached", (q.folder / "summary.md").read_text())
        self.assertNotRegex("gpu_fault:unhandled exception 0xc0000005", live.FAULT)
        for text in ("GPU reset", "IOGPU access denied", "MTLCommandBufferErrorDomain", "GPU timeout"):
            self.assertRegex(text, live.FAULT)

    def test_health_gate_and_cleanup_stop(self):
        for target in ("idle", "cleanup", "disk", "lease"):
            with self.subTest(target=target):
                q = self.first_failure("A1", "timeout")
                with contextlib.ExitStack() as stack:
                    if target == "idle":
                        stack.enter_context(
                            patch("prbench.execute.idle", side_effect=[None, state.Halt("prefix occupied")])
                        )
                    if target == "cleanup":
                        stack.enter_context(
                            patch("prbench.resources.clean", side_effect=ValueError("unsafe cleanup"))
                        )
                    if target == "disk":
                        check = stack.enter_context(patch("prbench.live.shutil.disk_usage"))
                        check.return_value.free = 123
                    if target == "lease":
                        stack.enter_context(
                            patch.object(q, "check_lock", side_effect=state.Halt("lost lease"))
                        )
                    with self.assertRaises(state.Halt):
                        execute.execute(q, self.lease)
                self.assertEqual(q.display_state("pr-2"), "not reached")
                self.assertIn("stop queue", (q.folder / "summary.md").read_text())

    def test_repeated_hangs(self):
        q = state.create(self.config({"pr": 1}, {"pr": 2}, EXPLICIT))
        self.mode = {"A1": "timeout"}
        with self.assertRaisesRegex(state.Halt, "repeated"):
            execute.execute(q, self.lease)
        self.assertEqual(q.display_state("flags"), "not reached")

    def test_bad_revision_and_network_retries(self):
        problem = subprocess.CalledProcessError(128, ["git"], stderr="HTTP 503")
        from prbench.revisions import Resolver

        pin = Resolver.pin
        calls = []

        def flaky(resolver, repo, revision):
            if revision == self.one:
                calls.append(revision)
                raise problem
            return pin(resolver, repo, revision)

        with patch.object(Resolver, "pin", flaky):
            q = state.create(self.config({"pr": 1}, EXPLICIT, retries={"git": 1}))
        self.assertEqual(len(calls), 2)
        self.assertEqual(q.jobs["pr-1"]["state"], "skipped")
        self.assertEqual(execute.execute(q, self.lease), 1)
        self.assertEqual(q.jobs["flags"]["state"], "completed")
        self.assertIn("HTTP 503", (q.folder / "summary.md").read_text())
        self.assertEqual(state.Queue().spec["experiments"][0]["skip"]["retries"], 1)
        q = state.create(self.config(EXPLICIT | {"candidate": {"revision": "missing-branch"}}, {"pr": 2}))
        self.assertEqual(q.jobs["flags"]["state"], "skipped")
        q.db.execute("DELETE FROM jobs WHERE id='flags' and queue=?", (q.folder.name,))
        with self.assertRaisesRegex(ValueError, "corrupt queue"):
            state.Queue()

    def test_checkout_failure_isolated(self):
        q = state.create(self.config(EXPLICIT, {"pr": 1}))
        original = resources.prepare

        def prepare(q, a):
            if "flags" in Path(a["tree"]).parts:
                raise subprocess.CalledProcessError(128, ["git", "worktree", "add"], stderr="missing commit")
            return original(q, a)

        with patch("prbench.resources.prepare", prepare):
            self.assertEqual(execute.execute(q, self.lease), 1)
        f = q.jobs["flags"]["attempts"][0]["failures"][0]
        self.assertEqual((f["exit"], f["phase"], f["arm"]), (128, "preparing", "A"))
        self.assertEqual(q.jobs["pr-1"]["state"], "completed")

    def test_retry_skipped_is_a_separate_plan(self):
        problem = subprocess.CalledProcessError(1, ["git"], stderr="temporary fixture failure")
        with patch("prbench.revisions.Resolver.pin", side_effect=problem):
            q = state.create(self.config({"pr": 1}, EXPLICIT))
        old = (q.folder / "plan.lock.json").read_bytes()
        with (
            patch.object(cli, "exclusive", lambda: contextlib.nullcontext(self.lease)),
            patch("sys.argv", ["winmac-pr-bench", "retry", "pr-1"]),
        ):
            self.assertEqual(cli.main(), 0)
        new = state.Queue()
        self.assertNotEqual(new.folder, q.folder)
        self.assertEqual(list(new.jobs), ["pr-1"])
        self.assertEqual(new.jobs["pr-1"]["state"], "completed")
        self.assertEqual(old, (q.folder / "plan.lock.json").read_bytes())

    def test_cache_bootstrap_and_reuse(self):
        q = state.create(self.config({"pr": 1}, {"pr": 2}, cache={"seed": "night"}))
        self.assertEqual(execute.execute(q, self.lease), 0)
        first, second = q.jobs.values()
        ref = first["published_seed"]
        self.assertEqual(first["attempts"][0]["cache_reuse"]["A"]["status"], "cold")
        for phase in second["attempts"][0]["cache_reuse"].values():
            self.assertEqual(phase["seed"], ref["id"])
        seed = seeds.catalog()[ref["id"]]
        self.assertEqual(seed["arm"], "A")
        self.assertTrue(seed["ready"])
        self.assertTrue(seeds.verify(seed).is_dir())
        self.assertFalse((seeds.verify(seed) / ".bench-warm.json").exists())
        report = (q.folder / "pr-2-results.md").read_text()
        for text in (
            "Cache reuse",
            "26503 processed",
            "25680 cached",
            "1 translated",
            "shards loaded/written 3/1",
        ):
            self.assertIn(text, report)
        self.assertIn("shader_translation", second["attempts"][0]["phase_totals"])
        again = state.create(self.config(EXPLICIT, cache={"mode": "seeded", "seed": "night"}))
        self.assertEqual(again.spec["experiments"][0]["cache"]["locked"], ref)
        with self.assertRaisesRegex(ValueError, "resumable"):
            seeds.remove(q.db, seed, False)
        self.mode["A1"] = "stop"
        with self.assertRaises(KeyboardInterrupt):
            execute.execute(again, self.lease)
        self.mode.clear()
        newer = seeds.freeze(
            q, q.spec["experiments"][0], "A", self.seed_fixture(), "night", True, {}, external=True
        )
        self.assertNotEqual(newer["id"], ref["id"])
        resumed = state.Queue(again.folder.name)
        self.assertEqual(execute.execute(resumed, self.lease), 0)
        self.assertEqual(resumed.jobs["flags"]["attempts"][-1]["cache_reuse"]["A"]["seed"], ref["id"])
        seeds.remove(q.db, seed, True)
        self.assertTrue(seeds.verify(seed).is_dir())
        seeds.remove(q.db, seed, False)
        self.assertNotIn(ref["id"], seeds.catalog())

    def seed_fixture(self):
        source = self.base / "daily"
        for name in (
            "shaders/fixture/ab/cd",
            "metal-cache-v2-family/ir/shader.ir",
            "pipelines/early-pipelines.txt",
            "pipelines/prebuilt-metal-pipelines.txt",
            "shaders/fixture/warm-pack.done",
            ".bench-warm.json",
        ):
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
        return source

    def test_candidate_import_cold_and_tamper(self):
        cold = {"mode": "cold"}
        q = state.create(self.config(EXPLICIT, cache=cold))
        source = self.seed_fixture()
        ref = seeds.freeze(q, q.spec["experiments"][0], "B", source, "candidate", True, {}, external=True)
        snap = seeds.verify(seeds.catalog()[ref["id"]])
        self.assertTrue((snap / "metal-cache-v2-family/ir/shader.ir").exists())
        self.assertTrue((snap / "pipelines/early-pipelines.txt").exists())
        self.assertFalse((snap / "pipelines/prebuilt-metal-pipelines.txt").exists())
        self.assertTrue((source / "shaders/fixture/warm-pack.done").exists())
        self.assertEqual(execute.execute(q, self.lease), 0)
        self.assertEqual(len(seeds.catalog()), 1)
        self.assertEqual(
            [v["status"] for v in q.jobs["flags"]["attempts"][0]["cache_reuse"].values()], ["cold", "cold"]
        )
        auto = state.create(self.config(EXPLICIT))
        self.assertEqual(auto.spec["experiments"][0]["cache"]["selection"], "bootstrap")
        required = {"mode": "seeded", "seed": "candidate"}
        for change in ({"profile": "series-s"}, {"cache": dict(required, seed="missing")}):
            with self.assertRaisesRegex(ValueError, "incompatible"):
                state.create(self.config(EXPLICIT, **({"cache": required} | change)))
        chosen = state.create(self.config(EXPLICIT, cache=required))
        file = snap / "shaders/fixture/ab/cd"
        file.chmod(0o600)
        file.write_text("substitution")
        with self.assertRaisesRegex(state.Halt, "changed"):
            execute.execute(chosen, self.lease)
        self.assertEqual((source / "shaders/fixture/ab/cd").read_text(), "shaders/fixture/ab/cd")
        self.assertFalse(seeds.directory(ref["id"]).is_symlink())

    def test_no_promotion_on_failure_or_budget_exhaustion(self):
        q = state.create(self.config({"pr": 1}, {"pr": 2}))
        self.mode[("pr-1", "A-prep1")] = "fail"
        self.mode[("pr-2", "B1")] = "cpu"
        self.mode[("pr-2", "B1-retry1")] = "cpu"
        self.assertEqual(execute.execute(q, self.lease), 1)
        self.assertFalse(any(s["ready"] for s in seeds.catalog().values()))
        self.mode.clear()
        with patch.object(seeds, "capacity", return_value=False):
            q = state.create(self.config(EXPLICIT))
            self.assertEqual(execute.execute(q, self.lease), 0)
            self.assertEqual(q.jobs["flags"]["attempts"][0]["cache_reuse"]["B"]["source"], "validated A")
        self.assertFalse(any(s["ready"] for s in seeds.catalog().values()))

    def test_cache_configuration(self):
        for policy in (
            {"mode": "bad"},
            {"mode": "seeded"},
            {"mode": "cold", "seed": "unexpected"},
            {"seed": "../foo"},
            {"allow_copy_fallback": 1},
            {"extra": True},
        ):
            with self.assertRaises(ValueError):
                self.config(EXPLICIT, cache=policy)
        self.assertNotIn(
            "seed", self.config(EXPLICIT | {"cache": {"mode": "cold"}}, cache={"seed": "default"})[0]["cache"]
        )

    def test_corrupted_seed_reference_and_unsafe_removal(self):
        q = state.create(self.config(EXPLICIT))
        ref = seeds.freeze(
            q, q.spec["experiments"][0], "A", self.seed_fixture(), "pinned", True, {}, external=True
        )
        seed = seeds.catalog()[ref["id"]]
        root = seeds.directory(ref["id"])
        saved = root.with_name("unrelated")
        root.rename(saved)
        root.symlink_to(saved)
        with self.assertRaises(state.Halt):
            seeds.remove(q.db, seed, False)
        self.assertTrue((saved / "manifest.json").is_file())
        root.unlink()
        saved.rename(root)
        pinned = state.create(self.config(EXPLICIT, cache={"mode": "seeded", "seed": ref["id"]}))
        pinned.jobs["flags"]["seed_lock"] = None
        with self.assertRaisesRegex(state.Halt, "differs from locked"):
            execute.execute(pinned, self.lease)
        self.assertEqual(self.calls, [])
