"""Recovery decisions survive process death. Never edit the original experiment plan."""

import time

from . import checkpoints, gpu, plan
from .config import require
from .failures import Halt, RunnerFailure
from .live import Live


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
        "classification": "GPU reset / access revoked",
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
    job.pop("stop", None)
    exhausted = len(events) > policy["retries"]
    decision = "unstable · skip after verified recovery" if exhausted else "verified · restart at A1"
    event.update(status="skipped" if exhausted else "recovered", decision=decision)
    for old in job["attempts"]:
        for failure in old.get("failures", []):
            if failure.get("gpu_event") == event["number"]:
                failure.update(health="passed", decision=decision)
    if exhausted:
        raise RunnerFailure("unstable GPU · retry budget exhausted", "unstable")
    a.setdefault("retries", {})["gpu"] = len(events)
    q.save(e["id"], "checking", decision)


def authorize(q, key, lease, check):
    """Recheck current preparation without changing the locked plan."""
    require(key in q.jobs, "unknown experiment")
    e = next(e for e in q.spec["experiments"] if e["id"] == key)
    job = q.jobs[key]
    require(
        job["state"] == "failed" and job.get("stop") and job["attempts"], "expected a stopped GPU experiment"
    )
    event = job.get("gpu_events", [])
    require(event and event[-1]["status"] == "pending", "expected a pending GPU recovery")
    require(plan.fingerprint(q.spec["experiments"]) == q.spec["tools"], "locked tooling changed")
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
        job.pop("stop", None)
        q.save(key, "interrupted", "authorized GPU recovery")
