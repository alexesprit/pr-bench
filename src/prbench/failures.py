"""Evidence shared by the live monitor, retry policy and queue reports."""

import json
import re
import subprocess


class Halt(RuntimeError):
    """Unsafe to continue with the next experiment."""


class GPUFailure(Halt):
    """A GPU execution fault that requires verified recovery before continuing."""


class RunnerFailure(ValueError):
    def __init__(self, reason, kind=None):
        super().__init__(reason)
        self.kind = kind


# The runner also calls CPU exceptions "gpu_fault:<match>". Never treat
# that prefix by itself as a device error or as evidence of a safe exit.
GPU_FAULT = re.compile(
    r"iogpu(?:commandbuffer|[ =:]+[1-9]|.*(?:denied|not permitted|access|fault|reset|timeout))"
    r"|gpu[ -]?(?:reset|hang|fault|timeout)|gpu_(?:reset|hang|timeout)|gpu_errors[\"' :=]+[1-9]"
    r"|MTL4?CommandQueueErrorDomain|MTLCommandBuffer(?:StatusError|ErrorDomain)|command buffer failed"
    r"|access[- ]revoked|faulted.*iogpu",
    re.IGNORECASE,
)
UNSAFE = re.compile(
    r"gpu_mem_ceiling|GPU MEM CEILING|GPU still holds"
    r"|failed (?:wine |process )?teardown|no space left on device|disk quota exceeded",
    re.IGNORECASE,
)
FAULT = re.compile(GPU_FAULT.pattern + "|" + UNSAFE.pattern, re.IGNORECASE)
ACCESS = re.compile(
    r"unhandled exception 0xc0000005\b|\baccess violation\b|\bEXCEPTION_ACCESS_VIOLATION\b", re.IGNORECASE
)
CPU = re.compile(ACCESS.pattern + r"|\bSIGSEGV\b", re.IGNORECASE)
ANSI = re.compile(r"\x1b\[[0-9;]*m")
WATCHDOG = re.compile(r"GPU/CRASH EARLY EXIT|watchdog timeout|log stall early exit|gpu_fault:", re.IGNORECASE)
SHADER = re.compile(
    r"offline prewarm mode=\w+ failed|shader compilation failed|failed to compile shader", re.IGNORECASE
)
CAMERA = {"script_camera_not_created", "script_camera_no_owner_tick", "camera_creation_failed"}
SCENARIO = {
    "player_or_scene_unavailable",
    "player_unavailable",
    "camera_not_on_route",
    "camera_telemetry_unavailable",
    "invalid_flight_route",
    "invalid_flight_waypoint",
    "flight_path_start_mismatch",
    "invalid_pass_count",
    "startup_timeout",
}
TRANSIENT = re.compile(
    r"timed? out|connection reset|temporary failure|could not resolve host|"
    r"couldn't connect|connection refused|(?:HTTP|error:)[ /]*(?:429|50[0234])\b|TLS connection was non-properly terminated",
    re.IGNORECASE,
)


def diagnostic(exc):
    detail = getattr(exc, "stderr", None)
    if isinstance(detail, bytes):
        detail = detail.decode(errors="replace")
    return (detail or str(exc) or type(exc).__name__).strip()[-1200:]


def transient(exc):
    return isinstance(exc, subprocess.TimeoutExpired) or bool(TRANSIENT.search(diagnostic(exc)))


def inspect_run(dest, record, rc):
    """Inspect both pass directories, including the runner's nested live warmup."""
    aborts = []
    access_log = None
    errors = []
    unreadable = None
    started = False
    evidence = record["diagnostics"] = []
    log = dest.with_suffix(".log")
    files = [log, dest / "prewarm-only.log", dest / "prewarm-recent.log"]
    for folder in (dest / "warmup-1", dest):
        files.append(folder / "winmac.log")
        flight = False
        for name in ("run-meta.json", "phase-markers.json", "score.json"):
            path = folder / name
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text())
                if name == "run-meta.json":
                    if reason := data.get("abort_reason"):
                        aborts.append(str(reason))
                        if ACCESS.fullmatch(str(reason).removeprefix("gpu_fault:")):
                            access_log = folder / "winmac.log"
                elif name == "phase-markers.json":
                    for event in data:
                        if event.get("event") == "error":
                            errors.append(str(event.get("name")))
                        if event.get("event") == "phase" and event.get("name") == "flight":
                            flight = True
                    if errors or aborts:
                        started |= flight
                elif data.get("overall", {}).get("gpu_errors") or any(
                    p.get("stats", {}).get("gpu_errors") for p in data.get("passes", [])
                ):
                    raise GPUFailure(f"GPU errors in {path}")
            except (ValueError, AttributeError, TypeError):
                unreadable = path
    record.update(abort=aborts[-1] if aborts else None, aborts=aborts, scenario_errors=errors)
    # The live monitor scans raw logs continuously. Recheck the diagnostic
    # artifacts on failure even when the adapter exited between samples.
    cpu = shader = watchdog = early = crash = confirmed_access = False
    for path in files:
        if not path.is_file() or (path != log and not (rc or aborts or errors or unreadable)):
            continue
        with path.open(errors="replace") as stream:
            for line in stream:
                line = ANSI.sub("", line)
                if m := UNSAFE.search(line):
                    raise Halt(f"{m[0]} in {path}")
                if m := GPU_FAULT.search(line):
                    raise GPUFailure(f"{m[0]} in {path}")
                if CPU.search(line):
                    cpu = True
                    if path == access_log and ACCESS.search(line):
                        confirmed_access = True
                elif WATCHDOG.search(line):
                    watchdog = True
                    crash |= "GPU/CRASH" in line or "gpu_fault:" in line
                elif SHADER.search(line):
                    shader = True
                elif re.search(
                    r"WinMac exited early \(code=-?\d+\)|game startup failed|unsupported feature",
                    line,
                    re.IGNORECASE,
                ):
                    early = True
                else:
                    continue
                if len(evidence) < 8:
                    evidence.append(f"{path.name} · {line.strip()[:240]}")
    if unreadable:
        raise Halt(f"unreadable runner evidence {unreadable}")
    timeout = False
    for reason in aborts:
        if UNSAFE.search(reason):
            raise Halt(reason)
        if GPU_FAULT.search(reason):
            raise GPUFailure(reason)
        if reason.startswith("bench_error:"):
            errors.append(reason.partition(":")[2])
        elif reason in ("hard_deadline", "log_stall"):
            timeout = True
        elif CPU.fullmatch(reason.removeprefix("gpu_fault:")):
            cpu = True
        else:
            raise Halt(f"ambiguous runner abort {reason}")
    if (watchdog and not (cpu or timeout)) or (crash and not cpu):
        raise Halt("unexplained watchdog or crash signal")
    if rc < 0:
        raise Halt(f"adapter terminated by signal {-rc}")
    if timeout:
        raise RunnerFailure(f"runner timeout ({record['abort']})", "timeout")
    if cpu:
        # Only retry when the live pass and its own runner metadata agree.
        # An offline compiler crash or a bare SIGSEGV is insufficient.
        retry = rc and confirmed_access and len(aborts) == 1 and not (errors or shader or watchdog)
        raise RunnerFailure("CPU exception / access violation", "cpu" if retry else None)
    if shader and rc:
        raise RunnerFailure("shader compilation or offline prewarm failed")
    if errors:
        if record.get("warm") and set(errors) == {"pipeline_quiet_timeout"}:
            raise RunnerFailure("pipeline queue did not settle before timeout", "cold")
        if record.get("warm") and set(errors) == {"pipeline_log_unavailable"}:
            raise RunnerFailure("pipeline telemetry missing or unreadable during warmup")
        if not started and set(errors) <= CAMERA:
            raise RunnerFailure(errors[-1], "camera")
        if set(errors) <= SCENARIO | CAMERA:
            raise RunnerFailure("scenario failed · " + ", ".join(dict.fromkeys(errors)))
        raise Halt(f"unrecognized scenario failure {errors}")
    if early and rc:
        raise RunnerFailure("startup failure or early game exit")
    if rc and rc != 2:
        raise Halt(f"unexplained adapter exit {rc}")


def details(f):
    return (
        f"{f['classification']} · {f['phase']} {f.get('arm', '')} · {f['reason']} · "
        f"exit {f.get('exit') if f.get('exit') is not None else '—'} · retries {f['retries']} · "
        f"health {f.get('health', 'unchecked')} · cleanup {f.get('cleanup', 'held')} · {f['decision']}"
    )
