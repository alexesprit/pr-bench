"""Wall-time accounting outside the runner and estimates from its phase artifacts."""

import time
from contextlib import contextmanager
from statistics import median

from .config import WORKLOAD


@contextmanager
def timed(owner, phase):
    start = time.monotonic()
    try:
        yield
    finally:
        times = owner.setdefault("seconds", {})
        times[phase] = times.get(phase, 0) + time.monotonic() - start


def warm_phases(record, dest):
    # macOS creation times survive writes to the same log. Missing boundaries
    # are unavailable, never substitute the parent invocation duration.
    for key, first, last in (
        ("shader_translation", "prewarm-only.log", "prewarm-only.log"),
        ("recent_pipelines", "prewarm-recent.log", "prewarm-recent.log"),
        ("shader_prewarm", "prewarm-only.log", "prewarm-recent.log"),
        ("live_warmup", "warmup-1/run-meta.json", "run-meta.json"),
    ):
        try:
            start = (dest / first).stat().st_birthtime
            end = (dest / last).stat()
            elapsed = (end.st_birthtime if key == "live_warmup" else end.st_mtime) - start
        except (OSError, AttributeError):
            continue
        if 0 <= elapsed <= record["seconds"]["warm_adapter"] + 1:
            record["seconds"][key] = elapsed


def totals(attempt):
    seconds = dict(attempt.get("seconds", {}))
    for r in attempt["runs"]:
        for name, value in r.get("seconds", {}).items():
            seconds[name] = seconds.get(name, 0) + value
    return seconds


def estimate(spec, jobs):
    # Don't extrapolate from another route, runtime or a failed/partial sequence.
    samples = {}
    pending = []
    for e in spec["experiments"]:
        job = jobs[e["id"]]
        if job["state"] == "skipped":
            continue
        signature = (
            e.get("profile"),
            e["track"],
            e["cooldown_seconds"],
            e.get("pipeline_quiet_seconds", 0),
            e.get("prewarm_jobs", {}).get("only", 1),
            e.get("build_jobs"),
            e.get("cache", {}).get("mode", "cold"),
            e.get("drawable"),
            tuple(
                (
                    a["runtime"],
                    tuple(
                        sorted(
                            (k, v)
                            for k, v in a["env"].items()
                            if k in WORKLOAD or k in ("WINMAC_METAL_DISPLAY_SYNC", "WINMAC_FRAME_HZ")
                        )
                    ),
                )
                for a in e["arms"].values()
            ),
        )
        if job["state"] in ("completed", "inconclusive"):
            a = job["attempts"][-1]
            samples.setdefault(signature, []).append(a["end"] - a["start"])
        elif job["state"] != "failed":
            elapsed = (
                time.time() - job["attempts"][-1]["start"]
                if job["attempts"] and "end" not in job["attempts"][-1]
                else 0
            )
            pending.append((signature, elapsed))
    if not pending or any(key not in samples for key, _ in pending):
        return None
    return sum(max(0, median(samples[key]) - elapsed) for key, elapsed in pending)
