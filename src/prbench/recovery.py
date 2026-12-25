"""Recovery decisions survive process death. Never edit the original experiment plan."""

import time
from pathlib import Path

from . import checkpoints, gpu, plan, resources
from .config import require
from .failures import GPU_FAULT, UNSAFE, Halt, RunnerFailure
from .live import Live
from .state import require_teardown


def new_event(q, e, a, record, confirmation):
    job = q.jobs[e["id"]]
    for r in a["runs"]:
        if not r["warm"]:
            r["superseded"] = True
    events = job.setdefault("gpu_events", [])
    event = {
        "at": record.get("end", time.time()),
        "arm": record["label"],
        "side": record["label"][0],
        "attempt": len(job["attempts"]),
        "status": "pending",
        "number": len(events) + 1,
        "decision": "sequence rejected",
        **confirmation,
    }
    events.append(event)
    return event


def recover(q, e, a, live):
    job = q.jobs[e["id"]]
    events = job.get("gpu_events", [])
    if not events or events[-1]["status"] != "pending":
        return
    event = events[-1]
    policy = e["gpu_recovery"]
    consecutive = 1
    for k in reversed(list(q.jobs)[: list(q.jobs).index(e["id"])]):
        other = q.jobs[k]
        if other.get("gpu_events"):
            consecutive += 1
        elif other["state"] != "skipped":
            break
    event.update(consecutive=consecutive, policy=policy)
    if not event.get("teardown_verified"):
        event.update(status="blocked", decision="unverified runner exit or teardown")
        raise Halt(event["decision"])
    limit = policy["consecutive_limit"]
    if not policy["enabled"] or (limit and consecutive >= limit):
        reason = "consecutive GPU fault circuit breaker" if policy["enabled"] else "GPU recovery disabled"
        event.update(status="blocked", decision=reason)
        raise Halt(reason)
    gpu.validate(q, e, a, live, event, policy)
    if "-prep" in event["arm"]:
        side = event["side"]
        entry = job["checkpoint"]["arms"][side]
        if not entry.get("offline"):
            resources.quarantine(q, Path(e["arms"][side]["cache"]), a)
            entry.pop("cache", None)
            entry.update(ready=False, reuse_offline=False)
    job.pop("stop", None)
    exhausted = len(events) > policy["retries"]
    side = "baseline A" if event["side"] == "A" else "candidate B"
    decision = (
        f"{side} GPU failure · skip after verified recovery" if exhausted else "verified · restart at A1"
    )
    event.update(status="skipped" if exhausted else "recovered", decision=decision)
    for old in job["attempts"]:
        for failure in old.get("failures", []):
            if failure.get("gpu_event") == event["number"]:
                failure.update(health="passed", decision=decision)
    if exhausted:
        raise RunnerFailure(f"{side} GPU failure · retry budget exhausted", "unstable")
    a.setdefault("retries", {})["gpu"] = len(events)
    q.save(e["id"], "checking", decision)


def authorize(q, key, lease, check, *, accept_cli_update=False, confirm=None):
    """Recheck current preparation without changing the locked plan."""
    require_teardown(q)
    require(key in q.jobs, "unknown experiment")
    e = next(e for e in q.spec["experiments"] if e["id"] == key)
    job = q.jobs[key]
    require(
        job["state"] == "failed" and job.get("stop") and job["attempts"], "expected a stopped GPU experiment"
    )
    tools = plan.check_tooling(q, accept_cli_update=accept_cli_update)
    events = job.get("gpu_events", [])
    proof = None
    attempt = job["attempts"][-1]
    if not events or events[-1]["status"] != "pending":
        require(
            GPU_FAULT.search(job["stop"]) and not UNSAFE.search(job["stop"]) and attempt["runs"],
            "expected a GPU stop with independent diagnostic evidence",
        )
        record = attempt["runs"][-1]
        path = Path(record["path"])
        require(
            record.get("end")
            and not record.get("valid")
            and path.is_relative_to(q.folder / "raw" / key)
            and path.resolve() == path,
            "unsafe GPU recovery log path or incomplete run record",
        )
        proof = gpu.confirmation(record)
        require(proof and proof["teardown_verified"], "unverified GPU fault evidence or runner teardown")
    else:
        require(events[-1].get("teardown_verified"), "unverified runner teardown")
    from .execute import materialize

    live = Live(q, lease)
    cp = job["checkpoint"]
    arm_plan = materialize(e, cp["generation"])
    checkpoints.restore(q, job, arm_plan, {"generation": cp["generation"], "builds": {}}, live, inspect=True)
    print("Verified plan", q.lock_sha, "· retained preparation", flush=True)
    for k, v in job["checkpoint"]["arms"].items():
        print(k, v["revision"], "· cache files", v.get("cache", {}).get("files", "unvalidated"))
    if not check:
        q.check_lock(lease)
        if confirm:
            confirm()
        if proof:
            new_event(q, e, attempt, record, proof)
        if accept_cli_update:
            job["recovery_tools"] = {"at": time.time_ns(), "tools": tools}
        job.pop("stop", None)
        q.save(key, "interrupted", "authorized GPU recovery")
