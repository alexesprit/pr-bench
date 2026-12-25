"""Queue-owned preparation records. A checkpoint never licenses sharing a cache."""

import hashlib
import json
import os
import stat
import uuid
from pathlib import Path

from . import builds, cache_stats, resources, shared
from .config import require
from .evidence import verify_retained_metal
from .failures import Halt
from .plan import digest
from .timing import timed


def seal(root):
    """Hash private native cache entries including readiness metadata, never follow links."""
    device = root.stat().st_dev
    sums = {k: hashlib.sha256() for k in ("native", "history", "marker")}
    files = 0

    def visit(folder):
        nonlocal files
        for item in sorted(folder.iterdir()):
            st = item.lstat()
            if st.st_dev != device or not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                raise Halt(f"unsafe cache checkpoint entry {item}")
            if stat.S_ISDIR(st.st_mode):
                visit(item)
                continue
            if st.st_nlink != 1:
                raise Halt(f"linked cache checkpoint entry {item}")
            rel = item.relative_to(root)
            if rel.parts[0] in (".pr-bench-owner", "images"):
                continue
            # WinMac atomically rewrites this hint on startup. It is neither a
            # compiled artifact nor proof of readiness.
            if rel.as_posix() == "pipelines/early-pipelines.txt":
                continue
            group = (
                "marker"
                if rel.name == ".bench-warm.json"
                else ("history" if rel.parts[0] == "pipelines" else "native")
            )
            with os.fdopen(os.open(item, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
                content = hashlib.file_digest(stream, "sha256")
                after = os.fstat(stream.fileno())
                if not os.path.samestat(st, after) or st.st_ctime_ns != after.st_ctime_ns:
                    raise Halt("cache changed while hashing")
            sums[group].update(os.fsencode(rel) + b"\0" + content.digest())
            files += 1

    visit(root)
    return {k: v.hexdigest() for k, v in sums.items()} | {"files": files}


def record_build(q, job, e, arm, attempt):
    cp = job.setdefault("checkpoint", {"plan": q.lock_sha, "generation": len(job["attempts"]), "arms": {}})
    cp["arms"][arm] = {"revision": e["arms"][arm]["revision"], "build": attempt["builds"][arm]}
    decision = attempt.get("build_reuse", {}).get(arm, {})
    if decision.get("verified"):
        cp["arms"][arm]["build_fingerprint"] = decision["fingerprint"]


def record_run(job, e, r):
    k = r["label"][0]
    entry = job["checkpoint"]["arms"][k]
    entry.pop("shared", None)
    if r["warm"]:
        entry.update(
            offline=r.get("prewarm_stats") or entry.get("offline"),
            warmup=r["path"],
            pipeline_waits=r["pipeline_waits"],
            backend=r["workload_evidence"]["validation"],
        )
    entry.update(
        settings=r["settings_checks"],
        score_digest=digest(Path(r["path"]) / "score.json"),
        activation=r["checks"],
        validated=r["path"],
        ready=r["cache"]["warm"] and all(c["passed"] for c in r["checks"]),
        geometry=r["geometry"],
        cache=seal(Path(e["arms"][k]["cache"])),
    )


def repair(q, e, a, live, k, entry):
    arm = e["arms"][k]
    raw = Path(a["raw"]) / ("repair-" + k + "-" + uuid.uuid4().hex)
    raw.mkdir()
    q.save(e["id"], "building", k)
    with timed(a, "build"):
        resources.quarantine(q, Path(arm["tree"]) / "target", a)
        if e.get("build_jobs"):
            report = {}
            builds.compile_pair(live, e | {"arms": {k: arm}}, raw, report)
            a.setdefault("repairs", []).append(report)
        actual = live.build(e, arm, raw, k, compiled=bool(e.get("build_jobs")))
        if arm.get("native_helper"):
            helper = str(Path(arm["tree"]) / "target/release/winmac")
            if actual[helper] != report["compilers"][k + "-native"]["sha256"]:
                raise Halt(f"{k} repaired native prebuilder changed during launcher verification")
    if actual != entry["build"]:
        entry.update(build=actual, ready=False, reuse_offline=False)
        entry.pop("preparation_fingerprint", None)
        entry.pop("shared", None)
    q.save(e["id"], "checking", "rebuilt " + k)


def restore(q, job, e, a, live, *, inspect=False):
    cp = job["checkpoint"]
    if (
        cp["plan"] != q.lock_sha
        or cp["generation"] != a["generation"]
        or type(cp["generation"]) is not int
        or not 1 <= cp["generation"] <= len(job["attempts"])
    ):
        raise Halt("checkpoint does not belong to locked plan")
    ready = set()
    notes = a.setdefault("checkpoint_events", [])
    for k, arm in e["arms"].items():
        entry = cp["arms"].get(k)
        if not entry:
            continue
        if entry["revision"] != arm["revision"]:
            raise Halt(f"{k} checkpoint revision changed")
        if (fingerprint := entry.get("build_fingerprint")) and shared.build_key(e, arm) != fingerprint:
            raise Halt(f"{k} shared build inputs changed since preparation")
        if (fingerprint := entry.get("preparation_fingerprint")) and (
            shared.preparation_key(q, e, arm, entry["build"]) != fingerprint
        ):
            raise Halt(f"{k} shared preparation inputs changed")
        try:
            changed = live.verify(e, arm) != entry["build"]
        except (FileNotFoundError, ValueError) as exc:
            if not str(exc).startswith(("bridge stale", "missing build artifact")):
                raise
            changed = True
        if changed:
            notes.append(f"{k} invalidated build · artifact changed")
            if inspect:
                raise Halt(notes[-1])
            repair(q, e, a, live, k, entry)
        else:
            notes.append(f"{k} reused verified build")
        a["builds"][k] = entry["build"]
        if not entry.get("cache"):
            continue
        root = Path(arm["cache"])
        current = seal(root)
        if current != entry["cache"]:
            notes.append(f"{k} invalidated cache · content changed")
            if inspect:
                raise Halt(notes[-1])
            if (
                current["native"] != entry["cache"]["native"]
                or current["history"] != entry["cache"]["history"]
            ):
                resources.quarantine(q, root, a)
                entry.pop("offline", None)
            entry.pop("cache")
            entry["ready"] = False
            entry["reuse_offline"] = bool(entry.get("offline"))
            continue
        if entry.get("offline"):
            cache_stats.validate(entry["offline"])
        if not entry.get("ready"):
            notes.append(f"{k} invalidated readiness · validation required")
            continue
        require(
            len(entry.get("pipeline_waits", [])) == 4 * len(e["passes"]),
            "missing pipeline readiness evidence in the preparation checkpoint",
        )
        if producer := entry.get("shared"):
            entry["backend"] = shared.evidence(q, producer, entry, arm)
            require(entry.get("offline") and entry.get("settings"), "incomplete shared preparation evidence")
            ready.add(k)
            notes.append(f"{k} reused validated shared preparation")
            continue
        score = Path(entry["validated"]) / "score.json"
        if (
            score.resolve() != score
            or not score.is_relative_to(q.folder / "raw" / e["id"])
            or not score.is_file()
        ):
            raise Halt("missing validation evidence")
        require(digest(score) == entry["score_digest"], "changed checkpoint score")
        data = json.loads(score.read_text())
        require(
            data["cache"]["warm"]
            and not data["cache"]["cold_reasons"]
            and data["meta"]["repo"] == arm["tree"]
            and data["meta"]["cache_policy"]["cache_dir"] == arm["cache"],
            "validation provenance mismatch",
        )
        if not entry.get("offline") or not entry.get("warmup") or not entry.get("settings"):
            raise Halt("incomplete preparation evidence")
        entry["backend"] = verify_retained_metal(entry, q.folder / "raw" / e["id"], arm)
        ready.add(k)
        notes.append(f"{k} reused shader prewarm, live warmup, cache and settings checks")
    return ready
