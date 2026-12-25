"""Immutable native cache snapshots and queue-local bootstrap decisions."""

import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from pathlib import Path

from . import paths, resources
from .config import WORKLOAD, require
from .failures import Halt
from .revisions import out
from .sizes import format_size
from .snapshots import artifacts, duplicate, inventory, safe_dir


def directory(key):
    require(re.fullmatch("[a-f0-9]{32}", key), "expected an exact seed ID")
    return paths.data_root() / "cache-seeds" / key


def catalog():
    db_path = paths.data_root() / paths.DATABASE
    if not db_path.is_file():
        return {}
    db = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
    try:
        items = {
            key: json.loads(data) | {"ready": bool(ready)}
            for key, data, ready in db.execute("SELECT id,data,ready FROM cache_seeds ORDER BY rowid")
        }
        require(all(key == s["id"] for key, s in items.items()), "corrupt seed catalog")
        return items
    finally:
        db.close()


def capacity():
    return len(catalog()) < 8


def identity(e, tools, arm="A"):
    a = e["arms"][arm]
    env = a["env"]
    converter = env.get("WINMAC_MSC_LIB")
    chip = tools["chip"]
    family = re.search(r"Apple M([1-5])\b", chip)
    return {
        "title_id": paths.machine.title_id,
        "chip": chip,
        "gpu_family": {"1": 7, "2": 8, "3": 9, "4": 9, "5": 10}.get(family[1]) if family else None,
        "macOS": tools["macOS"],
        "converter": converter,
        "converter_sha256": tools["files"][converter] if converter else None,
        "runtime": a["runtime"],
        "profile": e["profile"],
        # Ray selection is explicitly isolated by the lab. Other translation
        # differences can still yield partial hits under native namespaces.
        "rays": [env.get(k) for k in ("RAYS", "WINMAC_RAY_QUERIES", "WINMAC_RAY_EMPTY_PROGRAMS")],
    }


def pin(rows, tools):
    available = catalog()
    earlier = []
    for e in rows:
        policy = e.get("cache")
        if not policy or "skip" in e or policy["mode"] == "cold":
            continue
        name = policy.get("seed")
        explicit = policy["mode"] == "seeded"
        identity_a = identity(e, tools)
        e["seed_identity"] = identity_a
        if identity_a != identity(e, tools, "B"):
            require(not explicit, "arms require incompatible cache environments")
            policy["selection"] = "cold · different arm environments"
            continue
        baseline = e["arms"]["A"]

        def rank(s, baseline=baseline):
            overlap = sum(baseline["env"].get(k) == v for k, v in s["environment"].items() if k in WORKLOAD)
            return (overlap, s["revision"] == baseline["revision"], s["created"], s["id"])

        matches = [
            s
            for s in available.values()
            if s["ready"]
            and s["identity"] == identity_a
            and (not name or name in (s["name"], s["id"]))
            and (explicit or s["arm"] == "A")
        ]
        if matches:
            chosen = max(matches, key=rank)
            verify(chosen)
            policy.update(selection="snapshot", locked=reference(chosen))
        else:
            require(not explicit, f"missing or incompatible cache seed {name}")
            require(not name or not re.fullmatch("[a-f0-9]{32}", name), "unknown or incompatible seed ID")
            policy.update(
                selection="bootstrap",
                producers=[
                    p["id"]
                    for p in earlier
                    if p["seed_identity"] == identity_a and p["cache"].get("seed") == name
                ],
            )
            earlier.append(e)


def reference(seed):
    return {key: seed[key] for key in ("id", "name", "revision", "inventory")}


def bind(q, e, job):
    # Only producers named in this immutable plan may supply a new snapshot.
    # Persist the first choice, including a cold baseline, before any work.
    policy = e["cache"]
    if "seed_lock" in job:
        ref = job["seed_lock"]
        if policy.get("selection") == "bootstrap":
            if ref and not any(q.jobs[k].get("published_seed") == ref for k in policy["producers"]):
                raise Halt("invalid queue-local cache seed reference")
        elif ref != policy.get("locked"):
            raise Halt("cache seed reference differs from locked plan")
        return
    job["seed_lock"] = policy.get("locked")
    if policy.get("producers"):
        for key in policy["producers"]:
            ref = q.jobs[key].get("published_seed")
            if ref:
                job["seed_lock"] = ref
                break


def verify(seed, *, contents=False):
    root = directory(seed["id"])
    safe_dir(root)
    st = root.stat()
    marker = root / "manifest.json"
    if (
        [st.st_dev, st.st_ino] != seed["owner"]
        or marker.is_symlink()
        or not marker.is_file()
        or {p.name for p in root.iterdir()} != {"manifest.json", "data"}
        or json.loads(marker.read_text()) != {k: v for k, v in seed.items() if k != "ready"}
    ):
        raise Halt(f"seed ownership or manifest changed · {root}")
    safe_dir(root / "data")
    require(root.joinpath("data").stat().st_dev == st.st_dev, "foreign seed data volume")
    if contents and inventory(artifacts(root / "data", strict=True)) != seed["inventory"]:
        raise Halt("changed seed data")
    return root / "data"


def freeze(q, e, arm, source, name, fallback, record, *, external=False):
    require(capacity(), "seed count limit reached, remove unused snapshots first")
    safe_dir(source)
    key = uuid.uuid4().hex
    root = directory(key)
    require(
        root.resolve() == root and not source.is_relative_to(root.parent) and not root.is_relative_to(source),
        "unsafe or overlapping seed location",
    )
    root.mkdir(mode=0o700, parents=True)
    st = root.stat()
    data = root / "data"
    a = e["arms"][arm]
    try:
        data.mkdir(mode=0o700)
        content = duplicate(source, data, fallback, record)
        for file, *_ in artifacts(data, strict=True).values():
            file.chmod(0o400)
        info = {
            "id": key,
            "name": name,
            "owner": [st.st_dev, st.st_ino],
            "source": str(source),
            "revision": a["revision"],
            "arm": arm,
            "queue": q.folder.name,
            "experiment": e["id"],
            "identity": identity(e, q.spec["tools"], arm),
            "environment": a["env"],
            "inventory": content,
            "created": time.time(),
            "inventory_validated": time.time(),
            "validated": None if external else time.time(),
            "origin": "operator-declared source" if external else "validated baseline preparation",
            "transfer": record,
        }
        with (root / "manifest.json").open("x") as stream:
            json.dump(info, stream, indent=2)
        (root / "manifest.json").chmod(0o400)
        q.db.execute("INSERT INTO cache_seeds VALUES(?,?,?)", (key, json.dumps(info), int(external)))
    except BaseException:
        if (
            shutil.rmtree.avoids_symlink_attacks
            and root.resolve() == root
            and os.path.samestat(st, root.lstat())
        ):
            shutil.rmtree(root)
        raise
    return reference(info)


def initialize(q, e, attempt, arm):
    info = attempt.setdefault("cache_reuse", {}).setdefault(arm, {})
    policy = e["cache"]
    ref = q.jobs[e["id"]]["seed_lock"]
    dest = Path(e["arms"][arm]["cache"])
    resources.verify(q, dest)
    if any(p.name != ".pr-bench-owner" for p in dest.iterdir()):
        raise Halt("unexpected files in fresh arm cache")
    if not ref and (arm == "A" or policy.get("selection") != "bootstrap"):
        info["status"] = "cold"
        return
    if not ref:
        # A has just passed the real preparation, warm and geometry gates.
        source = Path(e["arms"]["A"]["cache"])
        resources.verify(q, source)
        job = q.jobs[e["id"]]
        prepared = job.get("checkpoint", {}).get("arms", {}).get("A", {}).get("ready")
        if not prepared and not any(
            r["warm"] and r["label"].startswith("A") and r.get("valid") for r in attempt["runs"]
        ):
            raise Halt("missing validated baseline for cache bootstrap")
        shared = attempt.get("cache_reuse", {}).get("A", {}).get("preparation") == "reused"
        if job.get("gpu_events") or shared or not capacity():
            info.update(
                source="validated A",
                retention="GPU recovery"
                if job.get("gpu_events")
                else ("shared baseline snapshot" if shared else "seed count limit reached"),
            )
            duplicate(source, dest, policy["allow_copy_fallback"], info)
            return
        ref = freeze(
            q,
            e,
            "A",
            source,
            policy.get("seed", e["profile"]),
            policy["allow_copy_fallback"],
            attempt.setdefault("snapshot_transfer", {}),
        )
        attempt["staged_seed"] = ref
    info.update(seed=ref["id"], source_revision=ref["revision"], status="verifying")
    seed = catalog().get(ref["id"])
    if (
        not seed
        or reference(seed) != ref
        or seed["identity"] != e["seed_identity"]
        or not (seed["ready"] or ref == attempt.get("staged_seed"))
    ):
        raise Halt(f"locked cache seed unavailable or changed · {ref['id']}")
    duplicate(verify(seed), dest, policy["allow_copy_fallback"], info, expected=ref["inventory"])


def _protected_queues(db, keys):
    from .state import Queue

    protected = {}
    for (name,) in db.execute("SELECT id FROM queues").fetchall():
        q = Queue(name, readonly=True)
        try:
            if all(j["state"] in ("completed", "inconclusive", "skipped") for j in q.jobs.values()):
                continue
            for e in q.spec["experiments"]:
                job = q.jobs[e["id"]]
                for ref in (
                    e.get("cache", {}).get("locked"),
                    job.get("seed_lock"),
                    job.get("published_seed"),
                ):
                    if ref and ref["id"] in keys:
                        protected.setdefault(ref["id"], set()).add(name)
        finally:
            q.db.close()
    return protected


def _delete(db, seed):
    require(shutil.rmtree.avoids_symlink_attacks, "unsafe seed removal unavailable")
    verify(seed)
    shutil.rmtree(directory(seed["id"]))
    db.execute("DELETE FROM cache_seeds WHERE id=?", (seed["id"],))


def remove(db, seed, dry):
    key = seed["id"]
    require(catalog().get(key) == seed, "unknown or changed seed")
    queues = _protected_queues(db, {key}).get(key)
    if queues:
        raise ValueError(f"seed referenced by resumable queue {min(queues)}")
    verify(seed, contents=True)
    print(
        "Would remove" if dry else "Removing",
        directory(key),
        format_size(seed["inventory"]["logical_bytes"]),
        "logical",
    )
    if not dry:
        _delete(db, seed)


def clean(db, dry, *, force=False, verbose=False):
    items = catalog()
    if not items:
        return 0
    protected = _protected_queues(db, items.keys())
    preview_kib = 0
    for key, seed in items.items():
        queues = protected.get(key)
        label = f"seed {key} ({seed['name']})"
        protection = f" · referenced by resumable queues {', '.join(sorted(queues))}" if queues else ""
        if queues and not force:
            if verbose:
                print(f"Keep · {label}{protection}")
            continue
        verify(seed, contents=True)
        if dry:
            size = int(out("du", "-sk", directory(key)).split()[0])
            preview_kib += size
            if verbose:
                print(f"Would remove · {label} · {format_size(size * 1024)} allocated (du){protection}")
        else:
            print(f"Removing · {label}{protection}")
            _delete(db, seed)
    return preview_kib
