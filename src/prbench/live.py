"""Live boundary. Only the lab adapter can start flights."""

import ctypes
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from . import cache_stats, paths, pipelines, title_data
from .config import require
from .evidence import evaluate
from .failures import ANSI, FAULT, UNSAFE, GPUFailure, RunnerFailure, inspect_run
from .plan import PREWARM_HOOK, check_tooling, clean_env, digest, verify_wine
from .resources import verify
from .revisions import git, out
from .state import Halt
from .timing import timed, warm_phases

OWNER = re.compile(
    r"(?:^|[ /])(?:run-bench-mac\.py|repro-native\.sh|wine(?:64)?(?:-preloader)?|wineserver|winmac\.exe)(?: |$)",
    re.IGNORECASE,
)


def survivor_pids(log):
    pids = []
    with log.open(errors="replace") as stream:
        for line in stream:
            if "killing surviving game" in line:
                match = re.search(r"killing surviving game pid=([1-9]\d*)\b", line)
                if not match:
                    raise Halt("cannot identify surviving game process")
                pids.append(int(match[1]))
    return pids


def idle(pgid=None, game=None, survivors=()):
    try:
        deadline = time.monotonic() + 45
        while True:
            listing = out("ps", "-Ao", "pid=,pgid=,comm=,args=", timeout=10)
            if not listing or OWNER.search(listing):
                raise Halt("process inventory unavailable or another Wine/benchmark process present")
            gpu = out("ioreg", "-r", "-d", "1", "-c", "AGXAccelerator", "-w0", timeout=10)
            memory = re.search(r'"In use system memory"\s*=\s*(\d+)', gpu)
            if not memory:
                raise Halt("AGX memory telemetry unavailable")
            used = int(memory[1])
            if used < 3_000_000_000:
                break
            if time.monotonic() >= deadline:
                raise Halt(f"GPU still holds {used} bytes after teardown")
            time.sleep(1)
        table = [line.split(None, 2) for line in listing.splitlines()]
        if any(len(row) != 3 or not row[0].isdigit() or not row[1].isdigit() for row in table):
            raise Halt("invalid process inventory")
        if set(survivors).intersection(int(row[0]) for row in table):
            raise Halt("game PID survived runner teardown")
        if pgid and any(int(row[1]) == pgid for row in table):
            raise Halt(f"process group {pgid} survived adapter exit")
        if game and Path(game).name.lower().endswith(".exe") and Path(game).name.lower() in listing.lower():
            raise Halt("game process still present")
        return {"agx_bytes": used, "wine_idle": True, "processes_clear": True}
    except (OSError, subprocess.SubprocessError) as exc:
        raise Halt("prefix or AGX idle check failed") from exc


def power():
    if "AC Power" not in out("pmset", "-g", "batt").splitlines()[0]:
        raise Halt("AC power required")
    return out("pmset", "-g", "custom")


def thermal():
    # NSProcessInfo.thermalState, sampled without a profiler or a helper process.
    lib = ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
    ptr = ctypes.c_void_p
    lib.objc_getClass.restype = lib.sel_registerName.restype = ptr
    send = ctypes.CFUNCTYPE(ctypes.c_ulong, ptr, ptr)(("objc_msgSend", lib))
    obj = send(lib.objc_getClass(b"NSProcessInfo"), lib.sel_registerName(b"processInfo"))
    return send(obj, lib.sel_registerName(b"thermalState"))


def artifacts(a):
    root = Path(a["tree"]) / "target"
    bridge = root / a["env"]["BRIDGE_DIR"]
    arch = "x86_64" if a["runtime"] == "rosetta" else "aarch64"
    paths = [
        root / "x86_64-pc-windows-gnullvm/release/winmac.exe",
        bridge / f"{arch}-windows/winmac_metal.dll",
        bridge / f"{arch}-unix/winmac_metal.so",
        bridge / "arm64-unix/winmac_metal.dylib",
        bridge / "gpu-family",
    ]
    if a.get("native_helper"):
        paths.append(root / "release/winmac")
    for path in paths:
        require(path.resolve() == path, f"foreign build artifact {path}")
        require(path.is_file() and path.stat().st_size, f"missing build artifact {path}")
    return {str(p): digest(p) for p in paths}


def command(spec, e, a, dest, warm):
    args = [
        sys.executable,
        str(paths.machine.runner),
        "--repo",
        a["tree"],
        "--game",
        a["game"],
        "--tracks-dir",
        str(paths.machine.virage_tracks),
        "--runtime",
        a["runtime"],
        "--track",
        e["route"],
        "--cache-dir",
        a["cache"],
        "--out-dir",
        str(dest),
        "--stall-timeout",
        str(spec["stall_timeout"]),
        *spec["preparation" if warm else "measured"].split(),
    ]
    for k, opt in (
        ("WINMAC_CONSOLE", "--console"),
        ("WINMAC_METALFX_FG", "--fg"),
        ("WINMAC_SET", "--set"),
        ("RAYS", "--rays"),
        ("WINMAC_FRAME_RATE", "--fps-cap"),
    ):
        if a["env"].get(k):
            args.extend([opt, a["env"][k]])
    overrides = a["env"].copy()
    if a.get("reuse_windows_build"):
        overrides["_WINMAC_WIN_BUILT"] = "1"
    if warm and a.get("native_helper"):
        overrides["_WINMAC_NATIVE_BUILT"] = "1"
    quiet = warm
    mod = pipelines.dll(dest.parent) if quiet else Path(a["mod"])
    args.extend(["--mods-dir", str(mod.parent)])
    if quiet:
        overrides.update(pipelines.options(e))
    for k, v in sorted(overrides.items()):
        args.extend(["--env", f"{k}={v}"])
    return args


def process_env(arm, jobs=None):
    env = clean_env() | arm["env"]
    if jobs:
        # The stock runner uses one environment for both offline passes.
        # Bash expands this fixed reference once, keeping the path literal.
        env.update(
            BASH_ENV="${PRBENCH_HOOK}",
            PRBENCH_HOOK=str(PREWARM_HOOK),
            PRBENCH_TREE=arm["tree"],
            PRBENCH_SHADER_JOBS=str(jobs["only"]),
        )
    return env


def verify_prewarm(dest, record, expected):
    observed = record["prewarm_jobs"] = {}
    stats = record["prewarm_stats"] = {}
    for mode, count in expected.items():
        with (dest / f"prewarm-{mode}.log").open(errors="replace") as stream:
            marker = stream.readline(128).strip()
        require(marker == f"pr-bench prewarm {mode} jobs={count}", f"unverified {mode} prewarm worker count")
        observed[mode] = count
        stats[mode] = cache_stats.offline(dest / f"prewarm-{mode}.log")
    cache_stats.validate(stats)
    record["offline_valid"] = True


def scan(paths, offsets):
    fault = None
    for path in paths:
        if path.is_file():
            with path.open("rb") as f:
                f.seek(offsets.get(path, 0))
                for line in f:
                    line = ANSI.sub("", line.decode(errors="replace"))
                    if m := UNSAFE.search(line):
                        return f"{m[0][:160]} in {path}"
                    if fault is None and (m := FAULT.search(line)):
                        fault = f"{m[0][:160]} in {path}"
                offsets[path] = max(0, f.tell() - 512)
    return fault


def drain_group(pid):
    deadline = time.monotonic() + 5
    while True:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return
        if time.monotonic() >= deadline:
            raise Halt(f"process group {pid} survived adapter exit")
        time.sleep(0.1)


class ChildStop:
    """Bounded escalation for a child started as its own session leader."""

    def __init__(self):
        self.stage = None
        self.deadline = 0
        self.forced = False

    def advance(self, proc, now, *, graceful=False):
        if now < self.deadline or proc.poll() is not None:
            return
        if self.stage is None and graceful:
            proc.send_signal(signal.SIGINT)
            self.stage, self.deadline = signal.SIGINT, now + 20
            return
        if self.stage == signal.SIGKILL:
            raise Halt(f"teardown timed out for pid {proc.pid}")
        sig = signal.SIGKILL if self.stage == signal.SIGTERM else signal.SIGTERM
        try:
            if os.getpgid(proc.pid) != proc.pid or os.getsid(proc.pid) != proc.pid:
                raise Halt(f"cannot verify process group ownership for pid {proc.pid}")
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        self.forced = True
        self.stage, self.deadline = sig, now + 2

    def wait(self, proc):
        try:
            proc.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            pass


class Live:
    stopped = False
    previous_timeout = False

    def __init__(self, q, lease):
        self.q, self.lease = q, lease
        self.power = None
        self.last = {}
        self.disk = {}
        self.job_key = None

    @contextmanager
    def child_boundary(self, label):
        """Persist the unverified boundary before launching, including on hard CLI exit."""
        proof = {"state": "pending", "label": str(label)}
        job = self.q.jobs[self.job_key] if self.job_key is not None else None

        def persist():
            if job is not None:
                remaining = max(0, job.get("cooldown_until", 0) - time.time())
                self.q.save(self.job_key, job["state"], job.get("step", ""), cooldown=remaining)

        if job is not None:
            job["teardown"] = proof
            persist()
        try:
            if self.stopped:
                proof["state"] = "verified"
                raise KeyboardInterrupt
            yield proof
        except BaseException as exc:
            if proof["state"] == "pending":
                proof.update(state="unresolved", reason=str(exc) or type(exc).__name__)
                persist()
                raise Halt(f"unresolved teardown · {label} · {proof['reason']}") from exc
            raise
        finally:
            if job is not None and proof["state"] == "verified":
                job.pop("teardown", None)
                persist()

    def check(self):
        if self.stopped:
            raise KeyboardInterrupt
        self.q.check_lock(self.lease)
        try:
            for root in (self.q.folder, paths.machine.cache_dir):
                while not root.exists():
                    root = root.parent
                free = shutil.disk_usage(root).free
                self.disk[str(root)] = free
                if free < 10 * 2**30:
                    raise Halt(f"less than 10 GiB free at {root} ({free} bytes)")
            current = power()
            if self.power is None:
                self.power = current
            if current != self.power:
                raise Halt("power mode changed")
            check_tooling(self.q)
            first = next(e for e in self.q.spec["experiments"] if "skip" not in e)
            verify_wine(paths.machine.wine, native=first["arms"]["A"]["runtime"] != "rosetta")
        except (OSError, subprocess.SubprocessError, KeyError, ValueError) as exc:
            raise Halt(f"cannot verify environment · {exc}") from exc

    def cooldown(self, seconds):
        for _ in range(seconds):
            if self.stopped:
                raise KeyboardInterrupt
            time.sleep(1)

    def process(self, args, a, log, dest=None, *, jobs=None):
        self.check()
        idle()
        if self.stopped:
            raise KeyboardInterrupt
        self.last = {"log": str(log)}
        paths = [log]
        if dest:
            paths += [
                dest / f
                for f in (
                    "winmac.log",
                    "warmup-1/winmac.log",
                    "prewarm-only.log",
                    "prewarm-recent.log",
                    "run-meta.json",
                    "warmup-1/run-meta.json",
                )
            ]
        fault = None
        unsafe = None
        gpu_seen = None
        offsets = {}
        start = time.monotonic()
        next_update = start + 30
        stop = ChildStop()
        timed_out = False
        with log.open("xb") as f, log.with_suffix(".thermal").open("x") as readings:

            def sample():
                level = thermal()
                print(time.time(), level, file=readings, flush=True)
                return level >= 2

            if sample():
                raise Halt("serious thermal pressure before launch")

            def live_pass():
                return dest and any(
                    (dest / suffix).is_file() for suffix in ("run-meta.json", "warmup-1/run-meta.json")
                )

            with self.child_boundary(log) as proof:
                proc = subprocess.Popen(
                    args,
                    cwd=a["tree"],
                    env=process_env(a, jobs),
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    pass_fds=(self.lease,),
                )
                self.last["pid"] = proc.pid
                while proc.poll() is None:
                    self.q.check_lock(self.lease)
                    observed = scan(paths, offsets)
                    if observed:
                        if UNSAFE.search(observed):
                            unsafe = unsafe or observed
                        else:
                            fault = fault or observed
                            if gpu_seen is None:
                                gpu_seen = time.monotonic()
                    if sample():
                        unsafe = unsafe or "serious thermal pressure"
                    now = time.monotonic()
                    if not self.q.refresh and now >= next_update:
                        print(
                            time.strftime("[%Y-%m-%d %H:%M:%S]"),
                            log.name,
                            f"· process elapsed {now - start:.0f}s",
                            flush=True,
                        )
                        next_update = now + 30
                    timed_out = now - start > 7200
                    # Give the runner watchdog time to save its diagnostic metadata.
                    watchdog_expired = gpu_seen is not None and now - gpu_seen >= 30
                    if self.stopped or unsafe or timed_out or watchdog_expired:
                        stop.advance(proc, now, graceful=bool(live_pass()))
                    stop.wait(proc)
                self.last["exit"] = proc.returncode
                # A live runner can own a second session. Only its cooperative
                # exit can account for that session after an interrupted flight.
                if stop.forced and live_pass():
                    raise Halt("forced live runner exit cannot verify its detached game session")
                drain_group(proc.pid)
                self.last["survivor_pids"] = survivor_pids(log) if dest else []
                self.last["teardown"] = idle(proc.pid, a["game"], self.last["survivor_pids"])
                proof["state"] = "verified"
                observed = scan(paths, offsets)
                if observed and UNSAFE.search(observed):
                    unsafe = unsafe or observed
                else:
                    fault = fault or observed
        if unsafe or fault:
            self.last["fault"] = unsafe or fault
        if unsafe:
            raise Halt(unsafe)
        if fault:
            if not dest:
                raise Halt(fault)
            raise GPUFailure(fault)
        if self.stopped:
            raise KeyboardInterrupt
        if timed_out:
            raise Halt(f"process timeout for pid {proc.pid}")
        self.check()
        return proc.returncode

    def verify_inputs(self, a):
        tree, cache = Path(a["tree"]), Path(a["cache"])
        try:
            for p in (tree, tree / "target", cache, tree.parent / "data"):
                verify(self.q, p)
            title_data.verify(a, tree.parent / "data")
        except (OSError, ValueError) as exc:
            raise Halt(f"resource ownership lost · {exc}") from exc
        require(
            git(tree, "rev-parse", "HEAD") == a["revision"]
            and git(tree, "rev-parse", "--git-common-dir") == a["store"]
            and not git(tree, "--no-optional-locks", "status", "--porcelain", "--untracked-files=no"),
            "worktree changed",
        )
        if preset := a.get("preset"):
            path = tree / preset["path"]
            require(
                path.resolve() == path and path.is_file() and digest(path) == preset["sha256"],
                "locked preset changed",
            )

    def verify(self, e, a):
        self.verify_inputs(a)
        files = artifacts(a)
        from .shared import extra_outputs

        files.update(extra_outputs(a))
        return files

    def build(self, e, a, raw, key, *, compiled=False):
        from .shared import build_arm

        native = a["runtime"] != "rosetta"
        cc = "arm64ec-w64-mingw32-clang" if native else "x86_64-w64-mingw32-gcc"
        compiler = shutil.which(cc, path=clean_env()["PATH"])
        if compiler is None:
            raise Halt(f"install {cc} and add it to PATH")
        env = build_arm(a)["env"] | {"WINMAC_BUILD_FSR4": "1" if a["env"].get("WINMAC_FSR4_ROOT") else "0"}
        require(
            self.process(
                ["sh", "tools/macos/metal-bridge.sh", "target/" + env["BRIDGE_DIR"], compiler],
                a | {"env": env},
                raw / f"{key}-bridge.log",
            )
            == 0,
            f"{key} Metal bridge build failed",
        )
        if compiled:
            artifacts(a)
            env["_WINMAC_WIN_BUILT"] = "1"
        rc = self.process(
            ["sh", "tools/macos/winmac.sh", "--version"], a | {"env": env}, raw / f"{key}-build.log"
        )
        self.last["exit"] = rc
        require(rc == 0, f"{key} build failed")
        return self.verify(e, a)

    def prewarm(self, e, a, record, build):
        """Run the pinned runner's offline function to completion before live launch."""
        dest = Path(record["path"])
        require(self.verify(e, a) == build, "artifacts changed before offline prewarm")
        dest.mkdir()
        env = a["env"] | pipelines.options(e)
        for flag, field in (
            ("_WINMAC_WIN_BUILT", "reuse_windows_build"),
            ("_WINMAC_NATIVE_BUILT", "native_helper"),
        ):
            if a.get(field):
                env[flag] = "1"
        script = """
import os, runpy, sys
from pathlib import Path

runner, repo, game, dest, cache = map(Path, sys.argv[1:])
offline = runpy.run_path(str(runner))["run_offline_prewarm"]
ok = offline(repo / "tools/macos/repro-native.sh", repo, game, dest, cache, os.environ.copy())
raise SystemExit(0 if ok is True else 1)
"""
        args = [
            sys.executable,
            "-c",
            script,
            str(paths.machine.runner),
            a["tree"],
            a["game"],
            str(dest),
            a["cache"],
        ]
        with timed(record, "shader_prewarm"):
            rc = self.process(
                args, a | {"env": env}, dest.with_suffix(".offline.log"), dest, jobs=e["prewarm_jobs"]
            )
        if rc:
            raise RunnerFailure(f"offline shader prewarm exited {rc}")
        require(self.verify(e, a) == build, "artifacts changed during offline prewarm")
        verify_prewarm(dest, record, e["prewarm_jobs"])

    def launch(self, e, a, record, build):
        dest = Path(record["path"])
        warm = record["warm"]
        args = command(self.q.spec, e, a, dest, warm)
        prewarmed = record.get("reuse_offline") or record.get("offline_valid")
        prewarm_arg = args.index("--prewarm") + 1
        if prewarmed:
            args[prewarm_arg] = "off"
        record["adapter_prewarm"] = args[prewarm_arg] == "always"

        def check_build(when):
            actual = self.verify(e, a)
            expected = build.copy()
            quiet = warm
            mod = pipelines.dll(dest.parent) if quiet else Path(a["mod"])
            require(mod.resolve() == mod, "unsafe mod DLL path")
            expected[str(mod)] = record["mod_sha256"]
            actual[str(mod)] = digest(mod)
            changes = {
                path: {"expected": expected.get(path), "observed": actual.get(path)}
                for path in actual.keys() | expected.keys()
                if actual.get(path) != expected.get(path)
            }
            if changes:
                record["artifact_changes"] = changes
                names = ", ".join(sorted(Path(p).name for p in changes))
                raise ValueError(f"artifacts changed {when} flight · {names}")

        check_build("before")
        if not warm:
            require((Path(a["cache"]) / ".bench-warm.json").is_file(), "warm marker lost")
        idle()
        self.q.save(
            e["id"], "warming" if warm else "measuring", record["label"], cooldown=e["cooldown_seconds"]
        )
        with timed(record, "cooldown"):
            self.cooldown(e["cooldown_seconds"])
        try:
            with timed(record, "warm_adapter" if warm else "scored"):
                rc = record["exit"] = self.process(
                    args,
                    a,
                    dest.with_suffix(".log"),
                    dest,
                    jobs=e["prewarm_jobs"] if warm and not prewarmed else None,
                )
        except Halt as exc:
            if "exit" in self.last:
                record["exit"] = self.last["exit"]
                try:
                    inspect_run(dest, record, record["exit"])
                except (Halt, RunnerFailure, OSError) as cause:
                    if str(exc) != str(cause):
                        raise type(exc)(f"{exc} · {cause}") from exc
            raise
        finally:
            if warm:
                warm_phases(record, dest)
                for phase, path in (
                    ("warmup", dest / "warmup-1" / "winmac.log"),
                    ("validation", dest / "winmac.log"),
                ):
                    if path.is_file():
                        count = cache_stats.archive_failures(ANSI.sub("", path.read_text(errors="replace")))
                        record.setdefault("archive_serialization_failures", {})[phase] = count
                if (
                    not prewarmed
                    and self.last.get("teardown")
                    and all((dest / f"prewarm-{mode}.log").is_file() for mode in ("only", "recent"))
                ):
                    try:
                        verify_prewarm(dest, record, e["prewarm_jobs"])
                    except (OSError, ValueError):
                        # Let the original failure through. Successful flights
                        # still require verified counters below.
                        pass
        try:
            inspect_run(dest, record, rc)
            if warm and not record.get("reuse_offline") and not record.get("offline_valid"):
                verify_prewarm(dest, record, e["prewarm_jobs"])
        except OSError as exc:
            raise Halt(f"cannot inspect runner diagnostics · {exc}") from exc
        check_build("during")
        if warm:
            pipelines.verify(e, dest, record)
        with timed(record, "analysis"):
            try:
                evaluate(e, a, dest, warm, record)
            except (ValueError, KeyError, TypeError, IndexError, OSError, subprocess.SubprocessError) as exc:
                if rc == 2 and not record.get("score"):
                    raise Halt("unexplained adapter exit 2 without score") from exc
                raise
        if rc:
            raise Halt(f"unexplained adapter exit {rc} despite valid score")
