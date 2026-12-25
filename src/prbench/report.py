"""Equal launch weights, with scorer window statistics kept distinct."""

import json
from collections import Counter
from pathlib import Path
from statistics import fmean

from . import cache_stats
from .config import describe_deviation, require
from .failures import details
from .sizes import format_size
from .state import write
from .timing import totals

METRICS = {
    "fps_mean": "Rendered FPS",
    "frame_ms_mean": "Frame ms",
    "gpu_ms_mean": "GPU ms",
    "process_cpu_pct": "Process CPU %",
    "cpu_gap_ms_med": "Median CPU gap ms",
    "upload_ms_mean": "Upload ms",
    "present_ms_mean": "Present ms",
    "sync_ms_mean": "Sync ms",
    "sub_ms_mean": "Submission ms",
    "frame_ms_med": "Median frame ms",
    "p50_ms": "Window p50 ms",
    "p95_ms": "Window p95 ms",
    "p99_ms": "Window p99 ms",
    "max_ms": "Peak CPU interval ms",
    "worst_ms_max": "Worst frame ms",
    "hitches": "Hitches",
    "over_100ms": "Over 100 ms",
    "skipped_draws": "Skipped draws",
    "gpu_errors": "GPU errors",
    "flight_ir_misses": "Flight IR misses",
    "flight_skipped_draws": "Flight skipped draws",
}


def measured(attempt):
    return [r for r in attempt["runs"] if r.get("valid") and not r["warm"] and not r.get("superseded")]


def complete(e, attempt):
    return [r["label"] for r in measured(attempt)] == e["order"]


def metrics(run):
    return run.get("overall", {}) | {k: v for k, v in run.get("cache", {}).items() if k.startswith("flight_")}


def comparison(rows, labels):
    result = {}
    for k in METRICS:
        if all(row.get(k) is not None for row in rows):
            aggregate = max if k in ("worst_ms_max", "max_ms") else fmean
            a, b = [
                aggregate(row[k] for row, label in zip(rows, labels) if label.startswith(side))
                for side in "AB"
            ]
            result[k] = {"A": a, "B": b, "delta": b - a, "percent": 100 * (b - a) / a if a else None}
    return result


def pacing(table):
    changes = []
    for k in ("over_100ms", "hitches"):
        if k in table and table[k]["delta"]:
            changes.append(
                ("more " if table[k]["delta"] > 0 else "fewer ")
                + ("stalls over 100 ms" if k == "over_100ms" else "hitches")
            )
    if any(
        worst and worst["B"] >= 100 and worst["B"] >= 1.5 * worst["A"]
        for worst in (table.get("worst_ms_max"), table.get("max_ms"))
    ):
        changes.append("larger worst stall")
    return changes


def analyze(e, attempt):
    require(complete(e, attempt), "incomplete sequence")
    runs = measured(attempt)
    zones = list(runs[0]["zones"])
    require(all(list(r["zones"]) == zones for r in runs), "zone order changed")
    overall = comparison([metrics(r) for r in runs], e["order"])
    tables = attempt["comparison"] = {"overall": overall}
    for zone in zones:
        tables[zone] = comparison([r["zones"][zone] for r in runs], e["order"])
    attempt.pop("reason", None)
    changes = attempt["pacing_changes"] = pacing(overall)
    diff = overall["fps_mean"]["percent"]
    attempt["fps_result"] = "Inconclusive"
    if e.get("kind", "performance") != "performance":
        attempt["reason"] = "Requires separate correctness or image review"
    elif e["threshold"] is None:
        attempt["reason"] = "Unvalidated detection threshold. Directional comparison only."
    elif abs(diff) < e["threshold"]:
        attempt["fps_result"] = "No measurable difference"
    elif any(
        (b["overall"]["fps_mean"] - a["overall"]["fps_mean"]) * diff <= 0
        for a, b in zip(
            [r for r in runs if r["label"].startswith("A")],
            [r for r in runs if r["label"].startswith("B")],
            strict=True,
        )
    ):
        attempt["reason"] = "Pair directions disagree"
    else:
        attempt["fps_result"] = "Improvement" if diff > 0 else "Regression"
    if not all(c["passed"] for r in runs for c in r["checks"]):
        attempt["reason"] = "Activation checks failed"
    elif attempt["fps_result"] == "Improvement" and any(c.startswith(("more", "larger")) for c in changes):
        attempt["reason"] = "FPS improved but pacing worsened"
    else:
        return attempt["fps_result"]
    return "Inconclusive"


def fmt(n):
    return "—" if n is None else f"{n:.2f}"


def short(value):
    text = " ".join(str(value).split()).replace("|", r"\|").replace("`", "'")
    return text if len(text) <= 110 else text[:109] + "…"


def workload(e, latest):
    lines = []
    if policy := e.get("cache"):
        lines.append(
            f"- Cache policy · {policy['mode']} · {policy.get('locked', {}).get('id', policy.get('selection', 'cold'))}"
        )
    if jobs := e.get("prewarm_jobs"):
        lines.append(
            f"- Offline workers · shader translation {jobs['only']} · recent pipelines {jobs['recent']}"
        )
    for k, a in e["arms"].items():
        env = a["env"]
        run = next((r for r in latest.get("runs", []) if r["label"].startswith(k) and r.get("valid")), {})
        g = run.get("geometry", {})
        sizes = " → ".join(g.get(key) or "?" for key in ("internal", "output", "drawable"))
        rays = env.get("RAYS", "default")
        if env.get("WINMAC_RAY_QUERIES") and rays == "1":
            rays += (
                f" ({len(env['WINMAC_RAY_QUERIES'].split(','))} selected)"
                if "," in env["WINMAC_RAY_QUERIES"]
                else ""
            )
        lines.append(
            f"- {k} `{a['revision']}` · {a['runtime']} · {env['WINMAC_CONSOLE']} · "
            f"observed {sizes} · {env.get('WINMAC_UPSCALER', 'default')} {env.get('WINMAC_UPSCALER_MODE', '')} · "
            f"FSR4 {env.get('WINMAC_FSR4', 'default')} · RAYS {rays} · FG {env['WINMAC_METALFX_FG']} · "
            f"cap {env.get('WINMAC_FRAME_RATE', 'default')} · sync {env.get('WINMAC_METAL_DISPLAY_SYNC', 'default')}"
        )
    for k, arm in e["arms"].items():
        if data := arm.get("title_data"):
            changes = ", ".join(
                f"{key} {short(change['saved'])} → {change['benchmark']}"
                for key, change in data["changes"].items()
            )
            lines.append(f"- {k} private settings · {changes or 'no conflicting saved values'}")
    a, b = (e["arms"][k]["env"] for k in "AB")
    diff = [
        k
        for k in sorted(a.keys() | b.keys())
        if a.get(k) != b.get(k)
        and k
        not in (
            "WINMAC_CACHE_DIR",
            "WINMAC_METAL_CACHE",
            "CARGO_TARGET_DIR",
            "WINMAC_DATA_DIR",
            "WINMAC_CONFIG",
        )
    ]
    for k in diff[:10]:
        lines.append(f"- `{k}` · `{short(a.get(k, 'unset'))}` → `{short(b.get(k, 'unset'))}`")
    if len(diff) > 10:
        lines.append(f"- {len(diff) - 10} further differences in the plan")
    return lines


def attempt_lines(a, index, key):
    root = f"raw/{key}/{index}"
    lines = [f"\n### [Attempt {index}]({root}/) · {a.get('result', 'unfinished')}\n"]
    lines.extend("- " + details(f).replace("\n", " ") for f in a.get("failures", []))
    lines.extend("- Checkpoint · " + note for note in a.get("checkpoint_events", []))
    if a.get("cleanup_held"):
        lines.append("- Cleanup · " + a["cleanup_held"])
    lines.extend(short(a[k]) for k in ("error", "cleanup_error", "reason") if a.get(k))
    for arm, decision in a.get("build_reuse", {}).items():
        detail = decision.get("source") or decision.get("reason", "")
        lines.append(f"- Build {arm} · {decision['status']} · {short(detail)}")
    if snapshot := a.get("baseline_snapshot"):
        lines.append(f"- Validated A snapshot · {snapshot['status']} · {fmt(snapshot.get('seconds'))} s")
    if snapshot := a.get("offline_snapshot"):
        lines.append(f"- Offline A snapshot · {snapshot['status']} · {fmt(snapshot.get('seconds'))} s")
    for arm, build in a.get("compilers", {}).items():
        lines.append(
            f"- [{arm} Cargo]({root}/{arm}-cargo.log) · {build['jobs']} jobs · "
            f"{fmt(build.get('seconds'))} s overlapping · exit {build.get('exit', 'unknown')}"
        )
    for r in a["runs"]:
        if r.get("superseded"):
            lines.append(f"- {r['label']} retained for diagnosis after sequence restart")
        if not r.get("valid"):
            lines.append(
                f"- [{r['label']}]({root}/{Path(r['path']).name}.log) rejected · {short(r.get('error', 'unfinished'))}"
            )
    if a.get("cache_reuse"):
        lines.append("\n#### Cache reuse\n")
        if staged := a.get("snapshot_transfer"):
            publication = a.get("published_seed", "unpublished")
            lines.append(
                f"- Baseline snapshot · {staged['status']} · {fmt(staged.get('seconds'))} s · {publication}"
            )
        if retries := sum(n for k, n in a.get("retries", {}).items() if k.startswith("cold-")):
            lines.append(f"- Cold preparation retries · {retries}")
        for arm, info in a["cache_reuse"].items():
            lines.append(
                f"- {arm} · {info.get('status', 'unfinished')} {info.get('seed', info.get('source', ''))} · {fmt(info.get('seconds'))} s"
            )
            if info.get("preparation"):
                lines.append(f"  - Live preparation {info['preparation']} from {info['source']}")
            if info.get("fallback") or info.get("retention"):
                lines.append("  - " + short(info.get("fallback") or info["retention"]))
            for run in a["runs"]:
                if run["warm"] and run["label"].startswith(arm):
                    duration = run.get("seconds", {}).get("warm_adapter")
                    lines.append(f"  - {run['label']} · {fmt(duration)} s · {cache_stats.summary(run)}")
                    if waits := run.get("pipeline_waits"):
                        times = ", ".join(fmt(w["seconds"]) for w in waits)
                        lines.append(f"    - Pipeline waits (before/after in seconds) · {times}")
    runs = measured(a)
    if runs:
        keys = (
            "fps_mean",
            "frame_ms_mean",
            "gpu_ms_mean",
            "worst_ms_max",
            "hitches",
            "over_100ms",
            "flight_ir_misses",
            "flight_skipped_draws",
            "gpu_errors",
        )
        lines += [
            "\n| Run | FPS | Frame ms | GPU ms | Worst ms | Hitches | >100 ms | IR misses | Skips | GPU errors |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        for r in runs:
            values = metrics(r)
            lines.append(
                f"| [{r['label']}]({root}/{Path(r['path']).name}/score.json) | "
                + " | ".join(fmt(values.get(k)) for k in keys)
                + " |"
            )
        lines.append("")
        for r in runs:
            for c in r.get("checks", []):
                check = c["check"]
                name = next(check[k] for k in ("setting", "log", "counter") if k in check)
                lines.append(
                    f"- {r['label']} {'passed' if c['passed'] else 'failed'} `{short(name)}` · "
                    f"{short(c['observed'])} · source {c.get('source', 'legacy evidence')}"
                )
    table = a.get("comparison", {}).get("overall", {})
    if table:
        lines += ["\n| Metric | A | B | Δ B−A | Δ % |", "|---|---|---|---|---|"]
        for k, v in table.items():
            lines.append(
                f"| {METRICS.get(k, k)} | {fmt(v['A'])} | {fmt(v['B'])} | {fmt(v['B'] - v['A'])} | {fmt(v['percent'])} |"
            )
        lines.append(
            f"\nFPS · {a.get('fps_result', '—')}. Observed pacing · "
            + (", ".join(a.get("pacing_changes", [])) or "no flagged change")
            + "."
        )
    durations = totals(a)
    lines += [
        "\nSeconds · "
        + " · ".join(
            f"{name} {fmt(durations.get(k))}"
            for k, name in (
                ("prepare", "prepare"),
                ("build", "build"),
                ("seed", "cache seeding"),
                ("warm_adapter", "warm adapter"),
                ("scored", "scored"),
                ("cooldown", "cooldown"),
                ("analysis", "analysis"),
                ("cleanup", "cleanup"),
            )
        ),
        "\nPreparation phases (estimated seconds) · shader prewarm "
        + fmt(durations.get("shader_prewarm"))
        + " (translation "
        + fmt(durations.get("shader_translation"))
        + " · recent "
        + fmt(durations.get("recent_pipelines"))
        + ")"
        + " · live warmup "
        + fmt(durations.get("live_warmup")),
    ]
    records = a.get("cleanup", [])
    if records:
        sizes = [
            f"{t} {format_size(sum(r['KiB'] for r in records if r.get('resource') == t) * 1024)}"
            for t in ("cache", "build")
            if any(r.get("resource") == t for r in records)
        ]
        if any("logical_bytes" in r for r in records):
            sizes.append(f"cache logical {format_size(sum(r.get('logical_bytes', 0) for r in records))}")
        released = [r["free_bytes_delta"] for r in records if "free_bytes_delta" in r]
        lines.append(
            "\nCleanup · du estimates (shared blocks possible) · "
            + " · ".join(sizes)
            + f" · {sum(r['action'] == 'removed' for r in records)}/{len(records)} removed"
            + (f" · observed free-space change {format_size(sum(released), signed=True)}" if released else "")
        )
    return lines


def gpu_by_arm(job):
    counts = {}
    for side in "AB":
        events = [ev for ev in job.get("gpu_events", []) if ev["arm"].startswith(side)]
        checks = [check for ev in events for check in ev.get("validation", [])]
        counts[side] = {
            "faults": len(events),
            "attempts": len(checks),
            "passed": sum(g["status"] == "passed" for g in checks),
        }
    return counts


def recovery_lines(job):
    lines = []
    if job.get("gpu_events"):
        for side, stats in gpu_by_arm(job).items():
            lines.append(
                f"- {side} · GPU faults {stats['faults']} · recovery checks passed {stats['passed']}/{stats['attempts']}"
            )
    for event in job.get("gpu_events", []):
        lines.append(f"- {event['arm']} · {event['classification']} #{event['number']} · {event['decision']}")
        for g in event.get("validation", []):
            kernel = g.get("kernel_fault", {})
            denied = next((s for s in kernel.get("events", []) if "deny submissions" in s.lower()), None)
            if denied:
                lines.append("  - " + denied)
            lines.append(
                f"  - {g['status']} · cooldown {g['cooldown']}s · Wine / Metal 4 readback "
                f"{'passed' if g.get('readback') else 'unverified'} · initial kernel events "
                f"{kernel.get('count', '—')} · new events {g.get('kernel_health', {}).get('count', '—')}"
            )
    return lines


def report(q):
    summary = [
        "# Benchmark queue\n",
        "Configuration comparisons. Rendered FPS changes are screening estimates.",
    ]
    counts = Counter(q.display_state(key) for key in q.jobs)
    summary.append("\n" + " · ".join(f"{n} {state}" for state, n in counts.items()))
    deviations = q.deviations
    approval = q.deviations_accepted if deviations else None
    if deviations:
        summary.extend(
            [
                "\n## Configuration deviations\n",
                "Accepted for this lock." if approval else "Approval required for this lock.",
                "",
                *("- " + describe_deviation(change) for change in deviations),
            ]
        )
    groups = {}
    for e in q.spec["experiments"]:
        key = e["id"]
        job = q.jobs[key]
        recovery = recovery_lines(job)
        verdict = job.get("result", q.display_state(key))
        issues = [e["skip"]] if "skip" in e else [f for a in job["attempts"] for f in a.get("failures", [])]
        issues = e.get("git_retries", []) + issues
        if issues:
            summary.append(f"\n### [{key}]({Path(e['report']).name}) · {verdict}\n")
            summary.append(
                " → ".join("`" + arm.get("revision", "unresolved") + "`" for arm in e["arms"].values()) + "\n"
            )
            summary.extend("- " + details(f).replace("\n", " ") for f in issues)
        if proof := job.get("teardown"):
            summary.append("\n**Teardown unverified** · " + short(proof.get("reason", proof["label"])))
        elif job.get("stop"):
            summary.append("\n**Queue stopped** · " + short(job["stop"]))
        summary.extend(recovery)
        attempts = job["attempts"]
        elapsed = (
            sum(a.get("end", a["start"]) - a["start"] for a in attempts)
            + e.get("git_seconds", 0)
            + e.get("planning_seconds", 0)
        )
        latest = attempts[-1] if attempts else {}
        fps = latest.get("comparison", {}).get("overall", {}).get("fps_mean", {})
        groups.setdefault(e["kind"], []).append(
            f"| [{key}]({Path(e['report']).name}) | {verdict} | {fmt(fps.get('percent'))} | {elapsed:.1f} |"
        )
        pull = e.get("pull", {})
        lines = [f"# {key} · {verdict}\n"]
        if recovery:
            lines.extend(["### GPU recovery", *recovery, ""])
        lines.extend("- " + details(f).replace("\n", " ") for f in e.get("git_retries", []))
        if "original_head" in pull:
            comparison = (
                "Original PR HEAD"
                if e["arms"]["B"]["revision"] == pull["original_head"]
                else "Prepared integration with recorded conflict resolutions or adaptations"
                if pull["adaptations"]
                else "Prepared integration with no adaptations recorded"
            )
            lines += [
                f"[PR #{pull['number']} · {short(pull['title'])}]({pull['url']})",
                "",
                f"- Candidate provenance · {comparison}",
                f"- Original PR HEAD · `{pull['original_head']}`",
                f"- Pinned upstream main · `{pull['upstream_main']}`",
                f"- Effective baseline · `{e['arms']['A']['revision']}`",
                f"- Prepared candidate · `{e['arms']['B']['revision']}`",
            ]
            lines.extend(
                f"- Dependency #{dep['pr']} · original `{dep['original_head']}` · applied `{dep['applied_revision']}`"
                for dep in pull["dependencies"]
            )
            if not pull["dependencies"]:
                lines.append("- Applied dependencies · none")
            lines.extend(f"- Conflict resolution or adaptation · {note}" for note in pull["adaptations"])
            lines.append("")
        if "skip" in e:
            lines.extend(f"- {k} `{a.get('revision', 'unresolved')}`" for k, a in e["arms"].items())
            lines.extend(["", details(e["skip"]), "", "[Plan](plan.lock.json) · [Evidence](results.json)"])
            write(Path(e["report"]), "\n".join(lines))
            continue
        lines += [
            e["activation"],
            "Visual correctness and display cadence require separate review.\n",
            f"**{e['profile']} · {Path(e['track']).name} · ABBA · {e['kind']}**",
            f"\nFPS threshold {str(e['threshold']) + '%' if e['threshold'] is not None else 'unvalidated'} · {e['threshold_origin']}\n",
            "### Locked settings and observed internal → output → drawable\n",
            *workload(e, latest),
        ]
        if "original_head" in pull:
            lines.extend(["", "<details>", "<summary>Requested launch flags for both arms</summary>", ""])
            for side, arm in e["arms"].items():
                flags = {
                    k: v
                    for k, v in arm["env"].items()
                    if (k.startswith("WINMAC_") or k == "RAYS")
                    and k
                    not in (
                        "WINMAC_CACHE_DIR",
                        "WINMAC_METAL_CACHE",
                        "WINMAC_DATA_DIR",
                        "WINMAC_CONFIG",
                        "WINMAC_GAME_DIR",
                        "WINMAC_MSC_LIB",
                        "WINMAC_FSR4_ROOT",
                    )
                }
                lines.extend(
                    [f"**Arm {side}**", "", "```json", json.dumps(flags, indent=2, sort_keys=True), "```", ""]
                )
                if preset := arm.get("preset"):
                    lines.extend(
                        [
                            f"Defaults supplied by preset `{preset['name']}` · SHA-256 `{preset['sha256']}`",
                            "",
                            "```json",
                            json.dumps(preset["workload_defaults"], indent=2, sort_keys=True),
                            "```",
                            "",
                        ]
                    )
            lines.extend(["</details>", ""])
        lines.extend("\n" + e[k] for k in ("notes", "limitations") if e.get(k))
        lines += [
            f"\nTotal {elapsed:.2f} s including Git {fmt(e.get('git_seconds'))} s and planning {fmt(e.get('planning_seconds'))} s.",
            "\n[Plan](plan.lock.json) · [Full evidence and zones](results.json) · [Queue](summary.md)",
            "\nEqual launch weights except peak intervals, which use the maximum. Window percentiles are medians across windows. Pacing flags are descriptive. — means unavailable.",
        ]
        for i, a in enumerate(attempts, 1):
            lines += attempt_lines(a, i, key)
        write(Path(e["report"]), "\n".join(lines))
    for kind, rows in groups.items():
        summary += [
            f"\n## {kind}\n",
            "| Experiment | Result | FPS Δ % | Seconds |",
            "|---|---|---|---|",
            *rows,
        ]
    write(
        q.folder / "results.json",
        json.dumps(
            {
                "plan": q.spec,
                "configuration_approval": {"accepted": approval, "lock_sha256": q.lock_sha},
                "jobs": q.jobs,
                "outcomes": {key: q.display_state(key) for key in q.jobs},
                "gpu_by_arm": {key: gpu_by_arm(job) for key, job in q.jobs.items()},
            },
            indent=2,
        ),
    )
    write(q.folder / "summary.md", "\n".join(summary))
    if not q.refresh:
        print(q.folder / "summary.md")
