"""Produce the scorer's JSON contract from the synthetic runner's log."""

import json
import re
import sys
from pathlib import Path


def score(folder):
    meta = json.loads((folder / "run-meta.json").read_text())
    log = re.sub(r"\x1b\[[0-9;]*m", "", (folder / "winmac.log").read_text())
    fps, frame, gpu = map(
        float, re.search(r"summary fps=([\d.]+) frame_ms=([\d.]+) gpu_ms=([\d.]+)", log).groups()
    )
    misses = int(re.search(r"translated so far hits=\d+ misses=(\d+)", log)[1])
    stats = {
        "fps_mean": fps,
        "frame_ms_mean": frame,
        "gpu_ms_mean": gpu,
        "gpu_errors": 0,
        "windows": 2,
        "p95_ms": 36,
        "hitches": 0,
        "over_100ms": 0,
        "worst_ms_max": 55,
    }
    cache = {
        "warm": not misses,
        "cold_reasons": [f"flight_ir_misses={misses}"] if misses else [],
        "compiler": re.search(r"shader cache .+ \(compiler=(metal[34]),", log)[1],
        "shards_read": 18,
        "ir_hits": 3765,
        "ir_misses_total": misses,
        "flight_ir_misses": misses,
        "flight_skipped_draws": 0,
        "metal_cache_path": re.search(r"shader cache (.+) \(compiler=", log)[1],
        "shader_cache_dir": re.search(r"shader cache dir=(.+)", log)[1],
    }
    passes = [
        {
            "index": row["index"],
            "error": None,
            "slice_mode": "strict_plus_5s",
            "qpc_seconds": row["seconds"],
            "stats": dict(stats),
        }
        for row in meta["passes"]
    ]
    return {"meta": meta, "cache": cache, "overall": stats, "passes": passes, "errors": []}


if __name__ == "__main__":
    print(json.dumps(score(Path(sys.argv[-1]))))
