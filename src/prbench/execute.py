"""A completed sequence is replayable for analysis. Partial sequences start fresh."""

import copy
import os
import re
import signal
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from . import builds, checkpoints, gpu, pipelines, recovery, resources, seeds, shared
from .config import require
from .failures import GPUFailure, RunnerFailure, diagnostic
from .live import Live, idle
from .progress import display
from .report import analyze, complete, measured, report
from .state import FINAL, Halt, require_teardown
from .timing import timed, totals

LAUNCH_RETRIES = {"camera", "cold", "cpu"}


def materialize(e, n):
    experiment = copy.deepcopy(e)
    for arm in experiment["arms"].values():
        for k in ("tree", "cache", "mod"):
            arm[k] = arm[k].replace("{attempt}", str(n))
        for k in (
            "WINMAC_CACHE_DIR",
            "WINMAC_METAL_CACHE",
            "CARGO_TARGET_DIR",
            "WINMAC_DATA_DIR",
            "WINMAC_CONFIG",
        ):
            arm["env"][k] = arm["env"][k].replace("{attempt}", str(n))
    experiment["raw"] = e["raw"].replace("{attempt}", str(n))
    return experiment


def verify_geometry(attempt, record, e):
    actual = record["geometry"]
    side = record["label"][0]
    arms = e["arms"]
    drawables = [arm.get("expected_drawable", e["drawable"]) for arm in arms.values()]
    drawable_key = "drawable" if drawables[0] == drawables[1] else f"drawable_{side}"
    expected_drawable = arms[side].get("expected_drawable", e["drawable"])
    require(record["warm"] or drawable_key in attempt, "missing preparation geometry")
    require(
        actual["drawable"] == attempt.setdefault(drawable_key, expected_drawable or actual["drawable"]),
        "drawable changed across launches",
    )
    env_a, env_b = (arm.get("workload", arm["env"]) for arm in arms.values())
    for field, keys in (
        ("output", ("WINMAC_OUTPUT",)),
        (
            "internal",
            (
                "WINMAC_RENDER_SIZE",
                "WINMAC_RENDER_SCALE",
                "WINMAC_UPSCALER_MODE",
                "WINMAC_CONSOLE",
                "WINMAC_OUTPUT",
                "WINMAC_UPSCALER",
            ),
        ),
    ):
        # Allow a deliberate A/B rendering difference, never drift within an arm.
        split = any(env_a.get(k) != env_b.get(k) for k in keys)
        ref = attempt.setdefault("geometry", {}).setdefault(side if split else "shared", {})
        require(ref.setdefault(field, actual[field]) == actual[field], f"{field} changed across launches")


def failure(a, job, exc, classification, live):
    f = {
        "experiment": a["experiment"],
        "revisions": a["revisions"],
        "phase": job["state"],
        "arm": job.get("step", ""),
        "classification": classification,
        "reason": diagnostic(exc),
        "retries": sum(a.get("retries", {}).values()),
        "exit": getattr(exc, "returncode", live.last.get("exit")),
        "decision": "pending health checks",
        "process": dict(live.last),
        "health": "unchecked",
        "cleanup": "held",
    }
    if f["phase"] in ("warming", "measuring") and a["runs"]:
        record = a["runs"][-1]
        f.update(exit=record.get("exit", f["exit"]), path=record["path"])
    if isinstance(exc, RunnerFailure):
        f["kind"] = exc.kind
    a.setdefault("failures", []).append(f)
    return f


def health(live, a):
    live.check()
    result = idle()
    a.setdefault("health_checks", []).append(
        {
            "at": time.time(),
            "idle": result,
            "free_bytes": dict(live.disk),
            "lease": True,
            "power_and_tools": True,
        }
    )


def measure(q, e, attempt, live):
    raw, key = Path(attempt["raw"]), e["id"]
    if raw.resolve() != raw or raw.exists():
        raise Halt("unsafe or reused raw directory")
    raw.mkdir(parents=True)
    job = q.jobs[key]
    recovery.recover(q, e, attempt, live)
    ready = set()
    cp = job.get("checkpoint")
    if cp:
        q.save(key, "checking", "preparation checkpoints")
        ready = checkpoints.restore(q, job, e, attempt, live)
        old = job["attempts"][cp["generation"] - 1]
        if not attempt.get("manual_retry"):
            attempt["retries"] = copy.deepcopy(job["attempts"][-2].get("retries", {})) | attempt.get(
                "retries", {}
            )
        for k in cp["arms"]:
            if cp["arms"][k].get("initialized"):
                provenance = cp["arms"][k].get("seed") or old.get("cache_reuse", {}).get(k, {}).get("seed")
                attempt.setdefault("cache_reuse", {})[k] = {
                    "status": "checkpoint" if k in ready else "revalidate",
                    **({"seed": provenance} if provenance else {}),
                }
        for field in ("drawable", "geometry"):
            if field in old:
                attempt[field] = copy.deepcopy(old[field])
        for k in sorted(ready):
            verify_geometry(attempt, {"warm": True, "label": k, "geometry": cp["arms"][k]["geometry"]}, e)
        q.save(key, "checking", "checkpoint verification complete")
    for k, a in e["arms"].items():
        if cp:
            for p in (
                Path(a["tree"]),
                Path(a["tree"]) / "target",
                Path(a["cache"]),
                Path(a["tree"]).parent / "data",
            ):
                resources.verify(q, p)
            continue
        live.last = {}
        live.check()
        q.save(key, "preparing", k)
        with timed(attempt, "prepare"):
            try:
                resources.prepare(q, a)
            except ValueError as exc:
                raise Halt(f"unsafe resource preparation · {exc}") from exc
    fingerprints = {}
    if not cp:
        attempt["build_reuse"] = {}
        for k, arm in e["arms"].items():
            contract = shared.build_contract(e, arm)
            consumers = sum(
                shared.build_contract(other, a) == contract
                for other in q.spec["experiments"]
                if "skip" not in other
                for a in other["arms"].values()
            )
            fingerprint = shared.build_key(e, arm) if consumers > 1 else None
            fingerprints[k] = fingerprint
            attempt["build_reuse"][k] = {
                "status": "build",
                "reason": "first compatible build" if fingerprint else "unique or unsupported build contract",
                "fingerprint": fingerprint,
            }
            if result := shared.restore_build(q, e, k, fingerprint, attempt, live):
                attempt["builds"][k] = result
    pending = {}
    for k, arm in e["arms"].items():
        fingerprint = fingerprints.get(k)
        if k not in attempt["builds"] and not (
            fingerprint and any(fingerprints.get(other) == fingerprint for other in pending)
        ):
            pending[k] = arm
    if e.get("build_jobs") and pending and not cp:
        q.save(key, "building", "+".join(pending))
        with timed(attempt, "build"):
            builds.compile_pair(live, e | {"arms": pending}, raw, attempt)
    for k, a in e["arms"].items():
        if cp and k in attempt["builds"]:
            continue
        live.last = {}
        q.save(key, "building", k)
        with timed(attempt, "build"):
            fingerprint = fingerprints.get(k)
            compiled_here = bool(e["build_jobs"] and k in pending)
            if k not in pending and k not in attempt["builds"]:
                if result := shared.restore_build(q, e, k, fingerprint, attempt, live):
                    attempt["builds"][k] = result
                elif e.get("build_jobs"):
                    compiled = {}
                    builds.compile_pair(live, e | {"arms": {k: a}}, raw, compiled)
                    attempt.setdefault("compilers", {}).update(compiled["compilers"])
                    compiled_here = True
            if k not in attempt["builds"]:
                attempt["builds"][k] = live.build(e, a, raw, k, compiled=compiled_here)
                if a.get("native_helper"):
                    helper = str(Path(a["tree"]) / "target/release/winmac")
                    compilation = job["attempts"][attempt["generation"] - 1]
                    if attempt["builds"][k][helper] != compilation["compilers"][k + "-native"]["sha256"]:
                        raise Halt(f"{k} native prebuilder changed during build verification")
                if fingerprint and shared.build_key(e, a) == fingerprint:
                    attempt["build_reuse"][k]["verified"] = True
                    try:
                        shared.publish_build(q, a, attempt["builds"][k], fingerprint, attempt)
                    except (OSError, ValueError) as exc:
                        attempt["build_reuse"][k]["reason"] = f"snapshot unavailable · {exc}"
            checkpoints.record_build(q, job, e, k, attempt)
            q.save(key, "building", k)

    live.check()
    q.save(key, "preparing", "external VIrage DLLs")
    with timed(attempt, "prepare"):
        hashes = pipelines.stage(raw, q.spec["tools"]["files"])
    attempt["mods"] = hashes
    for arm in e["arms"].values():
        arm["mod"] = str(pipelines.dll(raw, False))
    q.save(key, "preparing", "benchmark mod verified")

    baseline_key = None
    offline_key = None
    if (
        e["cache"]["mode"] != "cold"
        and sum(
            "skip" not in other and other["arms"]["A"]["revision"] == e["arms"]["A"]["revision"]
            for other in q.spec["experiments"]
        )
        > 1
    ):
        offline_key = shared.offline_key(q, e, e["arms"]["A"], attempt["builds"]["A"])
        baseline_key = shared.preparation_key(
            q, e, e["arms"]["A"], attempt["builds"]["A"], offline=offline_key
        )
    if baseline_key and "A" not in ready and "A" not in attempt.get("cache_reuse", {}):
        entry = job["checkpoint"]["arms"]["A"]
        with timed(attempt, "seed"):
            if shared.restore_baseline(q, e, attempt, entry, baseline_key):
                verify_geometry(attempt, {"warm": True, "label": "A", "geometry": entry["geometry"]}, e)
                ready.add("A")
                q.save(key, "preparing", "validated baseline snapshot")
            elif offline_key and shared.restore_offline(q, e, attempt, entry, offline_key):
                q.save(key, "preparing", "verified offline baseline snapshot")

    def launch(label, warm, suffix):
        live.last = {}
        live.check()
        stage = "warming" if warm else "measuring"
        record = {"label": label, "path": str(raw / (label + suffix)), "warm": warm, "start": time.time()}
        record["mod_sha256"] = hashes["quiet" if warm else "standard"]
        entry = job["checkpoint"]["arms"][label[0]]
        if not warm and "backend" in entry:
            record["prepared_backend"] = entry["backend"]
        if warm and entry.get("offline") and entry.get("reuse_offline"):
            record["reuse_offline"] = True
        attempt["runs"].append(record)
        q.save(key, stage, label)
        try:
            side = label[0]
            a = e["arms"][side]
            build = attempt["builds"][side]
            if warm and side == "A" and offline_key and not record.get("reuse_offline"):
                live.prewarm(e, a, record, build)
                entry.update(
                    offline=record["prewarm_stats"],
                    ready=False,
                    reuse_offline=True,
                    cache=checkpoints.seal(Path(a["cache"])),
                )
                try:
                    shared.publish_offline(q, e, attempt, record, offline_key)
                except (OSError, ValueError) as exc:
                    attempt.setdefault("checkpoint_events", []).append(
                        f"A offline snapshot unavailable · {exc}"
                    )
                q.save(key, stage, label)
            live.launch(e, a, record, build)
            verify_geometry(attempt, record, e)
            if warm or label != e["order"][-1]:
                checkpoints.record_run(job, e, record)
        except BaseException as exc:
            record["valid"] = False
            record["error"] = diagnostic(exc)
            if (
                warm
                and record.get("offline_valid")
                and not entry.get("offline")
                and not live.stopped
                and not any(record.get("archive_serialization_failures", {}).values())
            ):
                entry.update(
                    offline=record["prewarm_stats"],
                    ready=False,
                    reuse_offline=True,
                    cache=checkpoints.seal(Path(e["arms"][label[0]]["cache"])),
                )
            raise
        finally:
            record["end"] = time.time()
            record["process"] = dict(live.last)
            attempt["phase_totals"] = totals(attempt)
            if record.get("valid") or "error" not in record:
                q.save(key, stage, label)

    # One scheduler, additive budgets. Never splice a replacement score
    # into a failed sequence, even when the camera failed before flight.
    counts = attempt.setdefault("retries", {})
    steps = ["A", "B", *e["order"]]
    index = 0
    restart = 0
    while index < len(steps):
        warm = index < 2
        arm = steps[index]
        if index == 2:
            a, b = (e["arms"][side] for side in "AB")
            observed_a, observed_b = (job["checkpoint"]["arms"][side]["backend"] for side in "AB")
            for selector, field in (
                ("WINMAC_METAL_MTL4_COMPILER", "archive_compiler"),
                ("WINMAC_METAL4_CMD", "metal4_command_path_marker"),
            ):
                requested_a, requested_b = (
                    settings.get("workload", settings["env"]).get(selector) for settings in (a, b)
                )
                if observed_a[field] != observed_b[field] and (
                    None in (requested_a, requested_b) or requested_a == requested_b
                ):
                    q.save(key, "warming", "A/B workload verification")
                    raise ValueError(
                        f"undeclared A/B Metal workload difference · {selector} · "
                        f"A {observed_a[field]} · B {observed_b[field]}"
                    )
        if warm and arm in ready:
            index += 1
            continue
        if warm and arm not in attempt.get("cache_reuse", {}):
            q.save(key, "preparing", "cache " + arm)
            live.check()
            with timed(attempt, "seed"):
                seeds.initialize(q, e, attempt, arm)
                job["checkpoint"]["arms"][arm].update(
                    initialized=True, seed=attempt["cache_reuse"][arm].get("seed")
                )
            info = attempt["cache_reuse"][arm]
            if not q.refresh:
                print(
                    f"Cache {arm} · {info['status']} · {info.get('seed', info.get('source', ''))} · {info.get('seconds', 0):.2f}s",
                    flush=True,
                )
        label = (
            f"{arm}-prep{1 + sum(r['warm'] and r['label'].startswith(arm) for r in attempt['runs'])}"
            if warm
            else arm
        )
        before = len(attempt["runs"])
        try:
            launch(label, warm, f"-retry{restart}" if restart and not warm else "")
        except GPUFailure as exc:
            if len(attempt["runs"]) == before:
                raise
            record = attempt["runs"][-1]
            if record["label"] != label or record.get("valid") or not (proof := gpu.confirmation(record)):
                raise
            event = recovery.new_event(q, e, attempt, record, proof)
            f = failure(attempt, job, exc, proof["classification"], live)
            f.update(
                gpu_event=event["number"],
                retries=event["number"] - 1,
                decision="sequence rejected · verifying GPU",
            )
            q.save(key, "checking", proof["classification"])
            recovery.recover(q, e, attempt, live)
            q.save(key, "checking", "recheck prepared arms")
            ready = checkpoints.restore(q, job, e, attempt, live)
            if label.startswith("A") and offline_key and "A" not in ready:
                entry = job["checkpoint"]["arms"]["A"]
                if not entry.get("cache") and shared.restore_offline(
                    q, e, attempt, entry, offline_key, replace=True
                ):
                    q.save(key, "preparing", "verified offline baseline snapshot")
            restart += 1
            index = 0
            continue
        except RunnerFailure as exc:
            if exc.kind not in LAUNCH_RETRIES:
                raise
            budget = f"cold-{arm[0]}" if exc.kind == "cold" else exc.kind
            if counts.get(budget, 0) >= e["retries"].get(exc.kind, 0):
                raise
            counts[budget] = counts.get(budget, 0) + 1
            f = failure(attempt, q.jobs[key], exc, "retryable", live)
            q.save(key, "checking", label)
            health(live, attempt)
            f.update(
                health="passed",
                cleanup="retain builds and arm caches",
                decision="retry after launch cooldown",
            )
            if not warm:
                for r in measured(attempt):
                    r["superseded"] = True
                restart += 1
                index = 2
                if exc.kind == "cold":
                    affected = arm[0]
                    entry = job["checkpoint"]["arms"][affected]
                    entry.update(ready=False, reuse_offline=True)
                    if affected == "A":
                        rejected = job.setdefault("rejected_baselines", [])
                        for old in job["attempts"]:
                            rejected.extend(
                                ref["id"]
                                for ref in old.get("shared_baseline", {}).values()
                                if ref["id"] not in rejected
                            )
                        if entry.pop("preparation_fingerprint", None):
                            resources.quarantine(q, Path(e["arms"]["A"]["cache"]), attempt)
                            attempt["cache_reuse"]["A"]["fallback"] = "shared baseline cold; full preparation"
                            entry.update(reuse_offline=False, initialized=True)
                            for field in ("shared", "cache", "offline"):
                                entry.pop(field, None)
                    ready = set("AB") - {affected}
                    index = 0
                    attempt.setdefault("checkpoint_events", []).append(
                        f"{affected} invalidated live readiness · cold score"
                    )
                f["decision"] = "restart full sequence after launch cooldown"
            q.save(key, "checking", label)
        else:
            if warm:
                ready.add(arm)
                entry = job["checkpoint"]["arms"][arm]
                if arm == "A" and baseline_key and entry.get("ready") and entry.get("offline"):
                    try:
                        with timed(attempt, "seed"):
                            shared.publish_baseline(q, e, attempt, entry, baseline_key)
                    except (OSError, ValueError) as exc:
                        attempt.setdefault("checkpoint_events", []).append(f"A snapshot unavailable · {exc}")
                    q.save(key, "warming", label)
            index += 1


def experiment(q, locked, live, retry):
    key = locked["id"]
    job = q.jobs[key]
    live.job_key = key
    attempts = job["attempts"]
    if job.get("checkpoint", {}).get("retired"):
        job.pop("checkpoint", None)
    job.pop("result", None)
    job.pop("stop", None)
    resume_analysis = bool(attempts) and not retry and complete(locked, attempts[-1])
    if not resume_analysis:
        if attempts:
            attempts[-1].setdefault("end", time.time())
            if not complete(locked, attempts[-1]):
                attempts[-1].setdefault("error", "Partial sequence retained. Restarted from A1.")
        attempts.append(
            {
                "start": time.time(),
                "manual_retry": retry,
                "runs": [],
                "builds": {},
                "raw": locked["raw"].replace("{attempt}", str(len(attempts) + 1)),
            }
        )
    a = attempts[-1]
    generation = job.get("checkpoint", {}).get("generation", len(attempts))
    a["generation"] = generation
    e = materialize(locked, generation)
    e["raw"] = a["raw"]
    a.update(experiment=key, revisions={k: v["revision"] for k, v in e["arms"].items()})
    live.last = {}
    f = None
    try:
        seeds.bind(q, e, job)
        q.save(key, "checking")
        health(live, a)
        try:
            if not resume_analysis:
                measure(q, e, a, live)
            q.save(key, "analyzing")
            with timed(a, "analysis"):
                result = analyze(e, a)
            if a.get("reason") == "Activation checks failed":
                labels = ", ".join(
                    r["label"] for r in measured(a) if any(not c["passed"] for c in r["checks"])
                )
                f = failure(a, job, ValueError(a["reason"]), "recoverable", live)
                f["arm"] = labels
        except (
            ValueError,
            FileNotFoundError,
            subprocess.CalledProcessError,
            KeyError,
            TypeError,
            IndexError,
        ) as exc:
            unstable = isinstance(exc, RunnerFailure) and exc.kind == "unstable"
            if (job["state"] in ("checking", "cleaning") and not unstable) or (
                isinstance(exc, (KeyError, TypeError)) and job["state"] not in ("warming", "measuring")
            ):
                raise Halt(f"unverified state · {diagnostic(exc)}") from exc
            if isinstance(exc, FileNotFoundError) and job["state"] not in ("warming", "measuring"):
                raise Halt(diagnostic(exc)) from exc
            reason = diagnostic(exc)
            if "no space left" in reason.lower() or "corrupt" in reason.lower():
                raise Halt(reason) from exc
            exhausted = isinstance(exc, RunnerFailure) and exc.kind in LAUNCH_RETRIES
            f = failure(a, job, exc, "retryable" if exhausted else "recoverable", live)
            if exhausted:
                f["reason"] += " (retry budget exhausted)"
            a["error"] = f["reason"]
            result = "Failed"
            if f.get("kind") == "timeout" and live.previous_timeout:
                raise Halt("repeated runner timeouts") from exc
        live.previous_timeout = bool(f and f.get("kind") == "timeout")
        q.save(key, "cleaning")
        with timed(a, "cleanup"):
            health(live, a)
            cp = job.get("checkpoint", {})
            hold = f and (f.get("kind") == "unstable" or f["phase"] == "measuring")
            if not hold:
                resources.clean(q, e, generation, records=a.setdefault("cleanup", []))
                cp["retired"] = True
            else:
                a["cleanup_held"] = "retained for verified retry"
                resources.clean(q, e, generation, dry=True, records=a.setdefault("cleanup", []))
                for rec in a["cleanup"]:
                    rec["action"] = "keep"
        if f:
            f["cleanup"] = a.get("cleanup_held", "policy applied")
            q.save(key, "checking", cooldown=e["cooldown_seconds"] if a["runs"] else 0)
            if a["runs"]:
                with timed(a, "cooldown"):
                    live.cooldown(e["cooldown_seconds"])
                f["cooldown_seconds"] = e["cooldown_seconds"]
            health(live, a)
            f.update(
                health="passed",
                decision="continue · environment verified" if not retry else "individual retry finished",
            )
    except KeyboardInterrupt:
        a.update(error="Interrupted", end=time.time(), phase_totals=totals(a))
        q.save(key, "interrupted")
        report(q)
        raise
    except (Halt, OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError) as exc:
        reason = diagnostic(exc)
        if job["state"] == "cleaning":
            reason = f"cleanup paused · {reason}"
            a["cleanup_error"] = reason
        for previous in a.get("failures", []):
            if previous["decision"] == "pending health checks":
                previous.update(health="failed", decision="stop · " + reason)
        critical = failure(a, job, exc, "critical", live)
        critical.update(
            reason=reason,
            health="failed or unverified",
            decision="stop queue",
            cleanup=f.get("cleanup", "held") if f else "held",
        )
        critical["free_bytes"] = dict(live.disk)
        a.update(error=reason, end=time.time(), phase_totals=totals(a), result="Failed")
        job.update(result="Failed", stop=reason)
        q.save(key, "failed")
        report(q)
        raise Halt(reason) from exc
    a["end"] = time.time()
    a["phase_totals"] = totals(a)
    a["result"] = job["result"] = result
    publish = (
        None
        if f or job.get("gpu_events") or live.stopped or resume_analysis or result == "Failed"
        else a.get("staged_seed")
    )
    if publish:
        a["published_seed"] = publish["id"]
    q.save(
        key, {"Failed": "failed", "Inconclusive": "inconclusive"}.get(result, "completed"), publish=publish
    )
    report(q)


@contextmanager
def session(live):
    def stop(*_):
        live.stopped = True
        print("Stopping at a safe runner boundary", flush=True)

    old = {s: signal.signal(s, stop) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        try:
            yield
        finally:
            proc.terminate()
            proc.wait()
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)


def execute(q, lease, retry=None, *, approve=None):
    require_teardown(q)
    if retry:
        require(retry in q.jobs, "unknown experiment")
        require(q.jobs[retry]["state"] != "skipped", "skipped experiment needs a new plan")
    todo = [
        e
        for e in q.spec["experiments"]
        if (e["id"] == retry if retry else q.jobs[e["id"]]["state"] not in FINAL)
    ]
    if todo:
        for job in q.jobs.values():
            if job["state"] in ("warming", "measuring") and job["attempts"]:
                records = job["attempts"][-1]["runs"]
                if (
                    records
                    and "end" not in records[-1]
                    and any(
                        Path(records[-1]["path"]).with_suffix(suffix).exists()
                        for suffix in (".log", ".offline.log")
                    )
                ):
                    raise Halt("runner exited without a verified teardown record · inspect before restarting")
            if job.get("stop") and (
                job.get("gpu_events")
                or re.search(r"gpu|mtl4|metal|teardown|idle|lease|watchdog", job["stop"], re.IGNORECASE)
            ):
                raise Halt("GPU stop unresolved · inspect with recover EXPERIMENT --check")
            if retry and job.get("gpu_events") and job["gpu_events"][-1]["status"] == "pending":
                raise Halt("pending GPU recovery · use resume")
        live = Live(q, lease)
        if approve:
            approve()
        with session(live), display(q):
            for e in todo:
                experiment(q, e, live, bool(retry))
                if live.stopped:
                    raise KeyboardInterrupt
    q.status()
    report(q)
    return int(any(j["state"] in ("failed", "skipped") for j in q.jobs.values()))
