"""Read existing WinMac counters without interpreting shader keys."""

import re
from pathlib import Path

from .config import require
from .failures import ANSI

PROGRESS = re.compile(r"(\d+) of (\d+) containers \((\d+)%\)")
DXIL = re.compile(r"(\d+) (?:already )?cached, (\d+) translated, (\d+) refused")
SUMMARY = re.compile(r"^containers\s+(\d+) in [\d.]+ s:")
METAL = re.compile(
    r"^metal\s+(\d+) graphics IR warmed, (\d+) compute PSOs built, (\d+) compute cached, (\d+) failed"
)
RECENT = re.compile(
    r"Metal pipelines: (\d+) of (\d+) resolved.*?(\d+) skipped, (\d+) archive hits, (\d+) added, (\d+) write failures"
)
ARCHIVE_FAILURE = re.compile(r"\bbinary archive serialization failed\b", re.IGNORECASE)
ARCHIVE_COUNT = re.compile(r"^metal_archive\b.*\bfailures=(\d+)\b", re.MULTILINE)
ARCHIVE_READ = re.compile(
    r"winmac_metal:\s*shader cache\s+(.+?)\s+\(compiler=([^,]+),\s*(\d+)\s+(?:shards|pipeline archives) read"
)


def archive_failures(log):
    # The summary can include the individual diagnostics already in the log.
    return max(len(ARCHIVE_FAILURE.findall(log)), *(int(n) for n in ARCHIVE_COUNT.findall(log)), 0)


def verify_archive_writes(log, phase, record):
    failures = archive_failures(log)
    record.setdefault("archive_serialization_failures", {})[phase] = failures
    require(not failures, f"{phase} Metal archive serialization failed ({failures} failures)")


def verify_retained_writes(entry, raw):
    for phase, log in (
        ("validation", Path(entry["validated"]) / "winmac.log"),
        ("warmup", Path(entry["warmup"]) / "warmup-1" / "winmac.log"),
    ):
        require(
            log.is_relative_to(raw) and log.resolve() == log and log.is_file(),
            f"missing or foreign retained {phase} Metal log",
        )
        verify_archive_writes(ANSI.sub("", log.read_text(errors="replace")), phase, {})


def verify_compiler(env, observed, phase):
    expected = {"0": "metal3", "1": "metal4"}.get(env.get("WINMAC_METAL_MTL4_COMPILER"))
    require(
        not expected or expected == observed,
        f"{phase} Metal compiler mismatch (expected {expected}, observed {observed or 'missing'})",
    )


def offline(path):
    data = {}
    log = ANSI.sub("", path.read_text(errors="replace"))
    data["archive_serialization_failures"] = archive_failures(log)
    for line in log.splitlines():
        if "Shader pack scan skipped" in line:
            data["skipped_scan"] = True
        if "containers " in line:
            if match := PROGRESS.search(line):
                data.update(processed=int(match[1]), total=int(match[2]))
            if match := SUMMARY.match(line):
                data["distinct"] = int(match[1])
            if match := DXIL.search(line):
                data.update(cached=int(match[1]), translated=int(match[2]), refused=int(match[3]))
        elif line.startswith("metal_archive"):
            data["archive"] = {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", line)}
        elif match := METAL.match(line):
            data.update(
                graphics_ir_warmed=int(match[1]),
                compute_built=int(match[2]),
                compute_cached=int(match[3]),
                compute_failed=int(match[4]),
            )
        elif match := RECENT.search(line):
            data.update(
                resolved=int(match[1]),
                requested=int(match[2]),
                skipped=int(match[3]),
                archive_hits=int(match[4]),
                added=int(match[5]),
                write_failures=int(match[6]),
            )
    return data


def validate(data):
    only, recent = data["only"], data["recent"]
    for phase, stats in data.items():
        failures = stats.get("archive_serialization_failures", 0)
        require(not failures, f"offline {phase} Metal archive serialization failed ({failures} failures)")
    require(
        not only.get("skipped_scan")
        and only.get("distinct", 0) > 0
        and "cached" in only
        and only["cached"] + only["translated"] > 0
        and only["cached"] + only["translated"] + only["refused"] == only["distinct"]
        and only.get("processed") == only.get("total"),
        "missing or incomplete shader preparation",
    )
    require(
        not only.get("compute_failed")
        and not recent.get("write_failures")
        and not recent.get("skipped")
        and recent.get("resolved") == recent.get("requested")
        and not any(p.get("archive", {}).get("failures") for p in data.values()),
        "unfinished pipelines or failed Metal preparation",
    )


def summary(record):
    preparation = record.get("prewarm_stats", {})
    only = preparation.get("only", {})
    parts = []
    if "processed" in only:
        parts.append(f"{only['processed']} processed")
    if "cached" in only:
        parts.append(
            f"DXIL {only['cached']} cached / {only['translated']} translated / {only['refused']} refused"
        )
    cache = record.get("cache", {})
    if cache.get("ir_hits") is not None:
        parts.append(f"scorer IR hits/misses {cache['ir_hits']}/{cache.get('ir_misses_total', '—')}")
    for mode, stats in preparation.items():
        if archive := stats.get("archive"):
            parts.append(
                f"{mode} shards loaded/written {archive.get('shards_loaded', '—')}/{archive.get('shards_written', '—')}"
            )
    return " · ".join(parts)
