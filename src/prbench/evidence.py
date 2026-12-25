"""Check the stock scorer's results against the locked workload."""

import csv
import json
import math
import re
import statistics
import sys
from pathlib import Path

from . import cache_stats, paths, pipelines
from .config import require
from .failures import ANSI, RunnerFailure
from .revisions import git, out
from .state import Halt, write


def checks(arm, meta, log, metrics):
    evidence = []
    for c in arm["checks"]:
        if "log" in c:
            value = next((line[:500] for line in log.splitlines() if c["log"] in line), None)
            ok = value is not None
        elif "counter" in c:
            value = max((m["value"] for m in metrics if m["metric"] == c["counter"]), default=None)
            ok = value is not None and value >= c["min"]
        else:
            value = meta["env_overrides"].get(c["setting"])
            ok = value == c["equals"]
        evidence.append(
            {
                "check": c,
                "observed": value,
                "passed": ok,
                "source": "runtime log"
                if "log" in c
                else "runtime counter"
                if "counter" in c
                else "runner request",
            }
        )
    return evidence


def geometry(log, env, record):
    drawables = sorted(set(re.findall(r"drawable=(\d+x\d+)", log)))
    lines = "\n".join(
        line
        for line in log.splitlines()
        if " -> " in line and "last start" not in line and "in the background" not in line
    )
    pairs = set(re.findall(r"(?:MetalFX|FSR)[^\n]*?(\d+x\d+) -> (\d+x\d+)", lines, re.IGNORECASE))
    contexts = {
        (f"{w}x{h}", f"{ow}x{oh}")
        for w, h, ow, oh in re.findall(r"max_render=\[(\d+),\s*(\d+)\] max_output=\[(\d+),\s*(\d+)\]", log)
    }
    # A cached previous scaler may have been built speculatively at boot.
    sizes = pairs or contexts
    display = sorted(
        set(
            re.findall(
                r"(?:title window fitted to the screen|HDR mode:|Metal device ready through the bridge)[^\n]*",
                log,
            )
        )
    )
    record["display"] = {"drawables": drawables, "scalers": sorted(sizes), "details": display}
    require(len(drawables) == 1, "missing or changing drawable")
    require(len(sizes) <= 1, "changing render resolution")
    internal, output = next(iter(sizes), (None, None))
    record["geometry"] = {"internal": internal, "output": output, "drawable": drawables[0]}
    if env.get("WINMAC_OUTPUT"):
        require(output == env["WINMAC_OUTPUT"], "unexpected or missing output resolution")


def verify_settings(arm, log, record, phase):
    expected = arm["env"]["WINMAC_DATA_DIR"] + "\\" + paths.machine.title_id + "\\settings.ini"
    found = re.findall(r"^settings\s+(.+?\\settings\.ini): ", log, re.MULTILINE)
    caps = sorted(set(re.findall(r"frame-rate limit fps=(\d+)\b", log)))
    record.setdefault("settings_checks", {})[phase] = {"files": found, "caps": caps}
    require(found == [expected], f"{phase} missing or unexpected private settings path · {found}")
    require("frame-rate limit: the settings block does not hold" not in log, "title FPS override rejected")
    requested = arm.get("workload", arm["env"]).get("WINMAC_FRAME_RATE", "0")
    if requested != "0" and caps != [requested]:
        observed = ", ".join(caps) or "missing"
        return f"{phase} FPS cap mismatch (expected {requested}, observed {observed})"
    return None


def workload(e, a, meta, log, warm, record):
    env = a.get("workload", a["env"])
    geometry(log, env, record)
    gated = warm
    expected_mod = str(pipelines.dll(Path(record["path"]).parent)) if gated else a["mod"]
    require(
        meta["repo"] == a["tree"]
        and meta["repo_sha"] == git(a["tree"], "rev-parse", "--short", "HEAD")
        and meta["runtime"] == a["runtime"]
        and meta["console"] == env["WINMAC_CONSOLE"]
        and meta["game"] == a["game"]
        and meta["mod_dll"] == expected_mod
        and meta["track"] == e["route"],
        "runner identity mismatch",
    )
    policy = meta["cache_policy"]
    require(
        policy["cache_dir"] == a["cache"]
        and policy["max_warm_passes"] == int(warm)
        and policy["would_offline_prewarm"] == record["adapter_prewarm"]
        and policy["would_live_warmup"] == warm,
        "cache policy drift",
    )
    if a.get("reuse_windows_build"):
        require(meta["env_overrides"].get("_WINMAC_WIN_BUILT") == "1", "missing verified build flag")
    if a.get("native_helper"):
        require(
            meta["env_overrides"].get("_WINMAC_NATIVE_BUILT") == ("1" if warm else None),
            "unexpected native helper reuse policy",
        )
    if not gated:
        require(meta["env_overrides"].get("WINMAC_PACE_32", "0") in ("0", ""), "unexpected pace tracing")
    for k, v in a["env"].items():
        if gated and k == "WINMAC_PACE_32":
            continue
        require(meta["env_overrides"].get(k) == v, f"runtime override mismatch {k}")
    fg = env["WINMAC_METALFX_FG"] == "1"
    expected = [
        "console        Xbox Series " + env["WINMAC_CONSOLE"][-1].upper(),
        "MetalFX Frame Interpolation enabled" if fg else "frame generation not asked for",
        "rosetta=true" if a["runtime"] == "rosetta" else "rosetta=false",
    ]
    if env.get("WINMAC_VIRTUAL_4K_UI") == "1":
        expected.append("virtual 3840x2160 UI scaled to " + env.get("WINMAC_OUTPUT", ""))
    if env.get("WINMAC_UPSCALER") == "metalfx" and env.get("WINMAC_FSR4", "0") == "0":
        expected.append("MetalFX")
    mismatches = []
    if problem := verify_settings(a, log, record, "validation" if warm else "scored"):
        mismatches.append(problem)
    drawable = a.get("expected_drawable", e["drawable"])
    if drawable and record["geometry"]["drawable"] != drawable:
        mismatches.append(
            f"drawable changed (expected {drawable}, observed {record['geometry']['drawable']})"
        )
    require(not mismatches, " · ".join(mismatches))
    if "RAYS" in env:
        expected.append(
            "selected lighting: " + {"1": "hardware", "0": "stand-in", "compute": "compute"}[env["RAYS"]]
        )
    for token in expected:
        require(token in log, f"missing runtime evidence {token}")
    if env.get("WINMAC_FSR4", "0") != "0":
        require("first FSR 4 frame encoded" in log, "missing FSR 4 frame")
    if env.get("WINMAC_RAY_QUERIES") == "1":
        require("WINMAC_RAY_QUERIES=1: walks" in log, "missing hardware ray evidence")
    elif env.get("WINMAC_RAY_QUERIES", "0") != "0":
        programs = re.search(r"WINMAC_RAY_QUERIES: walks .*?programs=(\[.*?\])", log)
        require(
            programs and sorted(json.loads(programs[1])) == sorted(env["WINMAC_RAY_QUERIES"].split(",")),
            "ray selection mismatch",
        )
    if a["expected_internal"]:
        require(
            record["geometry"]["internal"] == a["expected_internal"],
            "unexpected or missing internal resolution",
        )
    require("gpu_errors=0" in log and "skipped=" in log, "missing GPU or compilation counters")
    if fg:
        require(
            "MTLFXFrameInterpolator creation failed" not in log
            and "MetalFX frame interpolation off" not in log,
            "frame generation unavailable",
        )


def flights(e, dest, data, metrics):
    events = json.loads((dest / "phase-markers.json").read_text())
    require(events[-1]["event"] == "finish" and events[-1]["name"] == "session", "missing finish")
    passes, specs = data["passes"], data["meta"]["passes"]
    require(
        [{"seconds": p["seconds"], "zone": p["zone"]} for p in specs] == e["passes"],
        "track changed",
    )
    count = len(e["passes"])
    require(len(passes) == len(specs) == count, "incomplete track")
    phases = [r for r in events if r["event"] == "phase" and r["name"] in ("warmup", "flight")]
    require(len(phases) == count * 2, "missing flight markers")
    zones, cpu = {}, []
    for i, (p, spec) in enumerate(zip(passes, specs), 1):
        seconds = spec["seconds"]
        require(
            p["index"] == spec["index"] == i
            and not p["error"]
            and p["slice_mode"] == "strict_plus_5s"
            and abs(p["qpc_seconds"] - seconds) < 2
            and p["stats"]["windows"] >= 2,
            f"invalid flight {i}",
        )
        warm, start = phases[2 * i - 2 : 2 * i]
        t = start["qpc_ticks"] / start["qpc_hz"]
        require(
            warm["name"] == "warmup"
            and start["name"] == "flight"
            and t - warm["qpc_ticks"] / warm["qpc_hz"] >= 13,
            "missing scenario warmup",
        )
        with (dest / f"p{i}-flight-camera.csv").open() as f:
            camera = list(csv.DictReader(f))
        require(
            camera
            and abs(float(camera[-1]["seconds"]) - seconds) < 2
            and all(math.isfinite(float(r["route_error_m"])) for r in camera),
            "missing camera evidence",
        )
        stats = p["stats"]
        require(
            all(
                stats[k] > 0 and math.isfinite(stats[k]) for k in ("fps_mean", "frame_ms_mean", "gpu_ms_mean")
            ),
            "missing measured frames",
        )
        samples = [
            r["value"]
            for r in metrics
            if r["metric"] == "process.cpu_percent" and t + 5 <= r["qpc_ns"] / 1e9 <= t + p["qpc_seconds"]
        ]
        if samples:
            cpu.extend(samples)
            stats["process_cpu_pct"] = statistics.fmean(samples)
        zones[f"{i}-{spec['zone']}"] = stats
    if cpu:
        data["overall"]["process_cpu_pct"] = statistics.fmean(cpu)
    return zones


def metal_cache(log, env, phase, record):
    """Read the bridge's archive record independently of the command backend."""
    cache_stats.verify_archive_writes(log, phase, record)
    rows = cache_stats.ARCHIVE_READ.findall(log)
    require(rows, f"{phase} missing Metal archive read evidence")
    path, compiler, count = rows[-1]
    path, compiler = path.strip(), compiler.strip()
    require(all(row[1].strip() == compiler for row in rows), f"{phase} Metal compiler changed during launch")
    require(compiler in {"metal3", "metal4"}, f"{phase} unknown Metal compiler {compiler}")
    cache_stats.verify_compiler(env, compiler, phase)
    metal4 = "Metal 4 command path active" in log
    command = env.get("WINMAC_METAL4_CMD")
    require(
        command not in {"0", "1"} or metal4 == (command == "1"),
        f"{phase} Metal command backend mismatch (expected Metal {'4' if command == '1' else '3'})",
    )
    return {"metal_cache_path": path, "compiler": compiler, "shards_read": int(count)}


def backend_evidence(log, archive):
    return {
        "archive_compiler": archive["compiler"],
        "metal4_command_path_marker": "present" if "Metal 4 command path active" in log else "absent",
    }


def require_same_backend(expected, observed, phase):
    require(
        expected == observed, f"{phase} Metal workload changed (expected {expected}, observed {observed})"
    )


def verify_retained_metal(entry, raw, arm):
    env = arm.get("workload", arm["env"])
    prepared = Path(entry["warmup"])
    observed = {}
    for phase, folder in (
        ("warmup", prepared / "warmup-1"),
        ("validation", prepared),
        ("retained score", Path(entry["validated"])),
    ):
        path = folder / "winmac.log"
        require(
            path.is_relative_to(raw) and path.resolve() == path and path.is_file(),
            f"missing or foreign retained {phase} Metal log",
        )
        log = ANSI.sub("", path.read_text(errors="replace"))
        observed[phase] = backend_evidence(log, metal_cache(log, env, phase, {}))
    baseline = entry.get("backend", observed["validation"])
    for phase, value in observed.items():
        require_same_backend(baseline, value, phase)
    return baseline


def evaluate(e, arm, dest, warm, record):
    data = json.loads(out(sys.executable, paths.machine.scorer, "--json", dest, cwd=dest))
    write(dest / "score.json", json.dumps(data, indent=2, allow_nan=False))
    meta, cache, overall = data["meta"], data["cache"], data["overall"]
    record.update(
        score=data, cache=cache, errors=data["errors"], abort=meta.get("abort_reason"), overall=overall
    )
    if overall.get("gpu_errors") or any(p.get("stats", {}).get("gpu_errors") for p in data["passes"]):
        raise Halt("GPU errors in score")
    require(not data["errors"] and not record["abort"] and overall["gpu_errors"] == 0, "runner aborted")
    log = ANSI.sub("", (dest / "winmac.log").read_text(errors="replace"))
    phase = "validation" if warm else "scored"
    env = arm.get("workload", arm["env"])
    archive = metal_cache(log, env, phase, record)
    backend = backend_evidence(log, archive)
    record["workload_evidence"] = {phase: backend}
    if not warm:
        require("prepared_backend" in record, "missing preparation Metal evidence")
        require_same_backend(record["prepared_backend"], backend, phase)
    for field, value in archive.items():
        require(cache.get(field) in (None, value), f"{phase} scorer Metal archive mismatch · {field}")
    cache.update(archive)
    write(dest / "score.json", json.dumps(data, indent=2, allow_nan=False))
    workload(e, arm, meta, log, warm, record)
    if warm:
        folder = dest / "warmup-1"
        warm_meta = json.loads((folder / "run-meta.json").read_text())
        require(
            warm_meta["env_overrides"].get("WINMAC_DATA_DIR") == arm["env"]["WINMAC_DATA_DIR"],
            "warmup data directory mismatch",
        )
        warm_log = ANSI.sub("", (folder / "winmac.log").read_text(errors="replace"))
        warm_archive = metal_cache(warm_log, env, "warmup", record)
        warm_backend = backend_evidence(warm_log, warm_archive)
        record["workload_evidence"]["warmup"] = warm_backend
        require_same_backend(warm_backend, backend, "validation")
        require(
            all(
                warm_meta["env_overrides"].get(k) == arm["env"][k]
                for k in ("WINMAC_METAL_MTL4_COMPILER", "WINMAC_METAL4_CMD")
                if k in arm["env"]
            ),
            "warmup Metal backend override mismatch",
        )
        if problem := verify_settings(arm, warm_log, record, "warmup"):
            raise ValueError(problem)
    metrics = [
        json.loads(s) for s in (dest / "metrics/virage.jsonl").read_text().splitlines() if s.startswith("{")
    ]
    record["zones"] = flights(e, dest, data, metrics)
    require(record["zones"] and overall["windows"] > 0, "no measured windows")
    record["checks"] = checks(arm, meta, log, metrics)
    if (
        not cache["warm"]
        and cache["cold_reasons"]
        and all(
            reason.startswith(("flight_skipped=", "flight_ir_misses=", "total_ir_misses=", "shards_read="))
            for reason in cache["cold_reasons"]
        )
    ):
        raise RunnerFailure(f"cold cache · {cache['cold_reasons']}", "cold")
    require(
        cache["warm"]
        and not cache["cold_reasons"]
        and cache["shards_read"]
        and cache["ir_hits"]
        and cache["ir_misses_total"] is not None
        and cache["flight_ir_misses"] is not None
        and cache["flight_skipped_draws"] is not None,
        "cold or missing cache evidence",
    )
    root = Path(arm["cache"])
    for key in ("metal_cache_path", "shader_cache_dir"):
        path = Path(cache[key].removeprefix("Z:").replace("\\", "/")).resolve()
        require(root in path.parents, f"foreign {key}")
    require((root / ".bench-warm.json").is_file() and any(root.rglob("*.metallib")), "empty cache")
    record["valid"] = True
