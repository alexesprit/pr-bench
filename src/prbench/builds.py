"""Concurrent, prefix-free Cargo builds. Only the caller writes queue state."""

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

from . import live
from .failures import Halt, RunnerFailure
from .plan import COMPILE, digest
from .shared import build_arm


def check_targets(e):
    targets = set()
    for arm in e["arms"].values():
        target = Path(arm["tree"]) / "target"
        if (
            not target.is_dir()
            or target.resolve() != target
            or str(target) != arm["env"]["CARGO_TARGET_DIR"]
            or target in targets
        ):
            raise Halt(f"unsafe parallel build directory {target}")
        targets.add(target)


def native_executable(path):
    identity = subprocess.check_output(["file", "-b", path], text=True, timeout=15)
    return "Mach-O 64-bit executable arm64" in identity


def install_helper(arm):
    target = Path(arm["tree"]) / "target"
    source = target / "native-src/target/release/winmac"
    dest = target / "release/winmac"
    if (
        source.resolve() != source
        or not source.is_file()
        or not os.access(source, os.X_OK)
        or not source.stat().st_size
        or dest.resolve() != dest
        or dest.exists()
    ):
        raise Halt("missing or foreign prewarm helper")
    if not native_executable(source):
        raise Halt("unexpected native prewarm helper architecture")
    dest.parent.mkdir(exist_ok=True)
    with source.open("rb") as src, dest.open("xb") as dst:
        shutil.copyfileobj(src, dst)
    dest.chmod(0o700)
    expected = digest(source)
    if digest(dest) != expected:
        raise Halt("native helper changed during installation")
    return expected


def reap(processes):
    # Only signal a group while we still own its unreaped session leader.
    for proc in processes.values():
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    for proc in processes.values():
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired as exc:
            raise Halt(f"compiler teardown timed out, inspect group {proc.pid}") from exc
    # A cancelled cargo can exit just before its rustc children. Give those
    # processes time to drain without sending any signal to an orphaned group.
    deadline = time.monotonic() + 5
    for proc in processes.values():
        while time.monotonic() < deadline:
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        live.idle(proc.pid)


def compile_pair(runner, e, raw, attempt):
    runner.check()
    live.idle()
    check_targets(e)
    jobs = e["build_jobs"]
    stage = "+".join(e["arms"])
    records = attempt["compilers"] = {}
    processes = {}
    tasks = dict(e["arms"])
    tasks.update({k + "-native": a for k, a in e["arms"].items() if a.get("native_helper")})
    logs = {k: raw / f"{k}-cargo.log" for k in tasks}
    offsets = {}
    start = time.monotonic()
    heartbeat = 30
    failure = None
    with runner.child_boundary(raw / "cargo.thermal") as proof:
        try:
            with (raw / "cargo.thermal").open("x") as readings:
                while True:
                    runner.q.check_lock(runner.lease)
                    level = live.thermal()
                    print(time.time(), level, file=readings, flush=True)
                    fault = live.scan(logs.values(), offsets)
                    if level >= 2 or fault:
                        raise Halt(fault or "serious thermal pressure during compilation")
                    if runner.stopped:
                        raise KeyboardInterrupt
                    elapsed = time.monotonic() - start
                    if elapsed > 7200:
                        raise Halt("parallel compilation timeout")
                    if not processes:
                        for k, arm in tasks.items():
                            env = live.process_env(build_arm(arm)) | {"CARGO_BUILD_JOBS": str(jobs)}
                            with logs[k].open("xb") as log:
                                proc = subprocess.Popen(
                                    [
                                        "bash",
                                        COMPILE,
                                        "native" if k.endswith("-native") else "windows",
                                        arm["revision"],
                                    ],
                                    cwd=arm["tree"],
                                    env=env,
                                    stdout=log,
                                    stderr=subprocess.STDOUT,
                                    pass_fds=(runner.lease,),
                                    start_new_session=True,
                                )
                                processes[k] = proc
                                records[k] = {"pid": proc.pid, "jobs": jobs, "log": str(logs[k])}
                        runner.q.save(e["id"], "building", stage)
                    running = []
                    finished = False
                    for k, proc in processes.items():
                        if proc.poll() is None:
                            running.append(k)
                        elif "exit" not in records[k]:
                            finished = True
                            records[k].update(exit=proc.returncode, seconds=elapsed)
                            if proc.returncode and failure is None:
                                failure = k
                    if failure or not running:
                        break
                    if finished:
                        runner.q.save(e["id"], "building", stage)
                    if not runner.q.refresh and elapsed >= heartbeat:
                        print(
                            f"Compiling {'+'.join(running)} · {jobs} jobs per process · {elapsed:.0f}s",
                            flush=True,
                        )
                        heartbeat += 30
                    try:
                        processes[running[0]].wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            reap(processes)
            proof["state"] = "verified"
            for k, proc in processes.items():
                if "exit" not in records[k]:
                    records[k].update(exit=proc.returncode, seconds=time.monotonic() - start, cancelled=True)
            if fault := live.scan(logs.values(), offsets):
                raise Halt(fault)
    runner.check()
    if failure:
        runner.last = records[failure]
        runner.q.save(e["id"], "building", failure[0])
        raise RunnerFailure(f"{failure} compilation failed · {logs[failure].name}")
    for k, arm in e["arms"].items():
        if arm.get("native_helper"):
            records[k + "-native"]["sha256"] = install_helper(arm)
