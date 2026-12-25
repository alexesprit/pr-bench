"""Fail-closed recovery through Wine, Metal 4 and the macOS unified log."""

import json
import re
import secrets
import shutil
import subprocess
import time
from pathlib import Path

from .failures import ANSI, FAULT, GPU_FAULT, UNSAFE, Halt
from .live import ChildStop, drain_group, idle
from .plan import WINMAC_HELPERS, clean_env, digest
from .title_data import windows

RESET = re.compile(r"\biogpu[=: ]+11\b|access[- ]revoked|GPU ?reset\b|IOGPU.*access denied", re.IGNORECASE)
KERNEL = re.compile(
    r"GPURestart|GPU.{0,40}(?:hang|reset|fault|timeout|restart)|Deny submissions|access.revoked|AGX.*(?:fault|timeout|panic)|IOGPU.*(?:error|fault|denied)",
    re.IGNORECASE,
)


def confirmation(record):
    """Identify GPU execution failures independently of teardown and runner metadata."""
    try:
        return _confirmation(record)
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
        raise Halt(f"cannot verify GPU fault evidence · {exc}") from exc


def _confirmation(record):
    process = record.get("process", {})
    teardown = process.get("teardown") or {}
    verified = (
        teardown.get("wine_idle") is True
        and teardown.get("processes_clear") is True
        and type(teardown.get("agx_bytes")) is int
        and 0 <= teardown.get("agx_bytes", -1) < 3_000_000_000
        and type(process.get("exit")) is int
    )
    root = Path(record["path"])
    abort = ""
    metadata_error = None
    for folder in (root, root / "warmup-1"):
        meta = folder / "run-meta.json"
        if meta.is_file():
            try:
                abort = json.loads(meta.read_text()).get("abort_reason") or abort
            except (ValueError, AttributeError, TypeError) as exc:
                metadata_error = exc
    result = None
    for log in (
        root / "winmac.log",
        root / "warmup-1" / "winmac.log",
        root / "prewarm-only.log",
        root / "prewarm-recent.log",
        root.with_suffix(".offline.log"),
        root.with_suffix(".log"),
    ):
        if not log.is_file():
            continue
        with log.open(errors="replace") as stream:
            for line in stream:
                line = ANSI.sub("", line)
                if UNSAFE.search(line):
                    return None
                if GPU_FAULT.search(line) and (result is None or RESET.search(line)):
                    result = {
                        "classification": "GPU reset / access revoked"
                        if RESET.search(line)
                        else "GPU execution failure",
                        "abort": abort,
                        "log": str(log),
                        "evidence": line.strip()[:500],
                        "teardown_verified": verified,
                    }
    if result is None and metadata_error is not None:
        raise metadata_error
    return result


def kernel(start, token=None):
    # Include a positive control from the same Wine process. A bare empty
    # result, incomplete log stream or a copy of the log command cannot pass.
    predicate = '(process == "kernel" AND (eventMessage CONTAINS[c] "GPU" OR eventMessage CONTAINS[c] "AGX"))'
    marker = f"prbench-metal4-ok-{token}"
    if token:
        predicate += f' OR eventMessage == "{marker}"'

    def stamp(at):
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at))

    end = ["--end", stamp(start + 12)] if not token and time.time() > start + 12 else []
    result = subprocess.run(
        [
            "log",
            "show",
            "--style",
            "ndjson",
            "--start",
            stamp(start),
            *end,
            "--predicate",
            predicate,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
        env=clean_env(),
    )
    rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    if (
        result.stderr.strip()
        or not rows
        or rows[-1].get("finished") != 1
        or rows[-1].get("count") != len(rows) - 1
    ):
        raise Halt("incomplete GPU log query")
    faults = [
        r["timestamp"] + " " + r["eventMessage"][:400]
        for r in rows[:-1]
        if KERNEL.search(r.get("eventMessage", ""))
    ]
    visible = any(
        r.get("eventMessage") == marker and r.get("senderImagePath", "").endswith("/prbench.so") for r in rows
    )
    return {"events": faults[:128], "count": len(faults), "probe_visible": visible}


def probe_command(live, args, root, env, log, timeout, record=None):
    live.check()
    idle()
    with log.open("xb") as stream, live.child_boundary(log) as proof:
        proc = subprocess.Popen(
            args,
            cwd=root,
            env=env,
            stdout=stream,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            pass_fds=(live.lease,),
        )
        if record is not None:
            record["pid"] = proc.pid
        deadline = time.monotonic() + timeout
        stop = ChildStop()
        while proc.poll() is None:
            now = time.monotonic()
            if live.stopped or now >= deadline:
                stop.advance(proc, now)
            stop.wait(proc)
        drain_group(proc.pid)
        teardown = idle(proc.pid)
        if record is not None:
            record.update(exit=proc.returncode, teardown=teardown)
        proof["state"] = "verified"
    if live.stopped:
        raise KeyboardInterrupt
    if stop.stage is not None:
        raise Halt(f"{log.name} timed out")
    return proc.returncode


def build(root, live):
    dll = root / "x86_64-windows/prbench.dll"
    lib = root / "x86_64-unix/prbench.so"
    exe = root / "probe.exe"
    dll.parent.mkdir()
    lib.parent.mkdir()
    args = ["bash", WINMAC_HELPERS / "build-probe.bash"]
    rc = probe_command(live, args, root, clean_env(), root / "compiler.log", 90)
    if rc:
        raise subprocess.CalledProcessError(rc, args)
    return exe, dll, lib


def probe(live, arm, root, event):
    if arm["runtime"] != "rosetta" or arm["env"].get("WINMAC_METAL4_CMD") != "1":
        raise Halt("no compatible Wine/Metal 4 health probe for this workload")
    if root.resolve() != root:
        raise Halt("unsafe probe path")
    root.mkdir()
    event["probe_dir"] = str(root)
    exe, dll, lib = build(root, live)
    token = f"{secrets.randbits(63) + 1:x}"
    wine = arm["env"]["WINE"]
    # Exercise Wine's PE -> Unix dispatcher. Keep all probe writes private.
    env = clean_env() | {
        "HOME": str(root),
        "WINEPREFIX": str(root / "prefix"),
        "WINEDLLPATH": str(root),
        "WINEDEBUG": "-all",
        "WINEDLLOVERRIDES": "mscoree,mshtml=;winedbg.exe=d",
    }
    event.update(wine=wine, token=token, binaries={p.name: digest(p) for p in (exe, dll, lib)})
    probe_command(live, [wine, exe, windows(dll), token], root, env, root / "probe.log", 60, event)
    text = (root / "probe.log").read_text(errors="replace")
    if event["exit"] or FAULT.search(text) or f"wine-metal4 completed {token}" not in text.splitlines():
        raise Halt("Wine/Metal 4 readback failed")
    event["readback"] = True
    # Only the new scratch prefix under our exclusive probe directory.
    prefix = root / "prefix"
    if prefix.resolve() != prefix or not prefix.is_dir() or not shutil.rmtree.avoids_symlink_attacks:
        raise Halt("unsafe probe prefix cleanup")
    shutil.rmtree(prefix)


def validate(q, e, a, live, fault, policy):
    """Always repeat the full gate after interruption. Never infer health from elapsed time."""
    key = e["id"]
    gate = {"start": time.time(), "cooldown": policy["cooldown_seconds"], "status": "checking"}
    fault.setdefault("validation", []).append(gate)

    def stage(label, cooldown=0):
        gate["phase"] = label
        q.save(key, "checking", label, cooldown=cooldown)

    try:
        stage("GPU release")
        gate["idle"] = idle()
        live.check()
        gate["kernel_fault"] = kernel(fault["at"] - 5)
        stage("GPU recovery cooldown", gate["cooldown"])
        live.cooldown(gate["cooldown"])
        live.check()
        gate["before_probe"] = idle()
        stage("Wine / Metal 4 readback")
        root = Path(a["raw"]) / ("gpu-" + secrets.token_hex(8))
        probe(live, e["arms"][fault["arm"][0]], root, gate)
        if gate.get("readback") is not True:
            raise Halt("unverified Wine/Metal 4 readback")
        stage("GPU kernel verification")
        live.cooldown(3)
        gate["kernel_health"] = kernel(gate["start"], gate["token"])
        if not gate["kernel_health"]["probe_visible"] or gate["kernel_health"]["count"]:
            raise Halt("GPU fault during recovery or missing Wine probe log")
        live.check()
        gate["after_probe"] = idle()
        gate["status"] = "passed"
    except KeyboardInterrupt:
        gate["status"] = "interrupted"
        raise
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        Halt,
    ) as exc:
        gate.update(status="failed", error=str(exc))
        raise Halt(f"GPU recovery failed at {gate['phase']} · {exc}") from exc
    finally:
        gate["end"] = time.time()
