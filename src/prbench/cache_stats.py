"""Read existing WinMac counters without interpreting shader keys."""

import re

from .config import require

PROGRESS = re.compile(r"(\d+) of (\d+) containers \((\d+)%\)")
DXIL = re.compile(r"(\d+) (?:already )?cached, (\d+) translated, (\d+) refused")
SUMMARY = re.compile(r"^containers\s+(\d+) in [\d.]+ s:")
METAL = re.compile(
    r"^metal\s+(\d+) graphics IR warmed, (\d+) compute PSOs built, (\d+) compute cached, (\d+) failed"
)
RECENT = re.compile(
    r"Metal pipelines: (\d+) of (\d+) resolved.*?(\d+) skipped, (\d+) archive hits, (\d+) added, (\d+) write failures"
)


def offline(path):
    data = {}
    with path.open(errors="replace") as stream:
        for line in stream:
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
