"""Queue journal and single-writer lease."""

import fcntl
import json
import os
import re
import sqlite3
import tempfile
import time
import uuid
import weakref
from contextlib import contextmanager
from pathlib import Path

from . import paths
from .config import require
from .failures import Halt, details
from .plan import digest, plan
from .timing import estimate

FINAL = {"completed", "failed", "inconclusive", "skipped"}


def require_teardown(q):
    for job in q.jobs.values():
        if proof := job.get("teardown"):
            raise Halt(f"unresolved teardown · {proof['label']} · {proof.get('reason', proof['state'])}")
        if re.search(r"process group .*survived adapter exit|monitor failed for pid", job.get("stop", "")):
            raise Halt("unresolved teardown in legacy journal · inspect the recorded processes")


def write(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        f.write(data + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


@contextmanager
def exclusive():
    lock = paths.lease_path()
    lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(lock.resolve() == lock, "unsafe execution lease")
    with lock.open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Halt("another queue command owns the prefix lock") from exc
        yield lease.fileno()


def has_queue():
    db_path = paths.data_root() / paths.DATABASE
    if not db_path.is_file():
        return False
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
        result = db.execute("SELECT 1 FROM queues LIMIT 1").fetchone()
    db.close()
    return bool(result)


def create(rows):
    root = paths.data_root()
    folder = root / "queues" / uuid.uuid4().hex
    require(folder.resolve() == folder, "unsafe queue path")
    folder.mkdir(mode=0o700, parents=True)
    spec = plan(json.loads(json.dumps(rows)), folder)
    lock = folder / "plan.lock.json"
    write(lock, json.dumps(spec, indent=2))
    with sqlite3.connect(root / paths.DATABASE) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS queues(id TEXT PRIMARY KEY, hash TEXT, config TEXT);
            CREATE TABLE IF NOT EXISTS jobs(queue TEXT, id TEXT, data TEXT, PRIMARY KEY(queue,id));
            CREATE TABLE IF NOT EXISTS cache_seeds(id TEXT PRIMARY KEY, data TEXT NOT NULL, ready INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS owned(queue TEXT, path TEXT PRIMARY KEY, dev INTEGER, inode INTEGER, token TEXT);
        """)
        db.execute("INSERT INTO queues VALUES(?,?,?)", (folder.name, digest(lock), json.dumps(rows)))
        for row in spec["experiments"]:
            db.execute(
                "INSERT INTO jobs VALUES(?,?,?)",
                (
                    folder.name,
                    row["id"],
                    json.dumps({"state": "skipped" if "skip" in row else "pending", "attempts": []}),
                ),
            )
    db.close()
    return Queue(folder.name)


class Queue:
    refresh = None

    def __init__(self, name=None, *, readonly=False):
        root = paths.data_root()
        require(has_queue(), f"no queue in {root}, use plan first")
        db_path = root / paths.DATABASE
        self.db = sqlite3.connect(
            db_path.as_uri() + "?mode=ro" if readonly else db_path, uri=readonly, isolation_level=None
        )
        weakref.finalize(self, self.db.close)
        if name is None:
            name = self.db.execute("SELECT id FROM queues ORDER BY rowid DESC LIMIT 1").fetchone()[0]
        require(re.fullmatch("[a-f0-9]{32}", name), "invalid queue ID")
        self.folder = root / "queues" / name
        row = self.db.execute("SELECT hash,config FROM queues WHERE id=?", (name,)).fetchone()
        require(row and self.folder.resolve() == self.folder, "unknown or unsafe queue")
        sha, config = row
        lock = self.folder / "plan.lock.json"
        require(sha == digest(lock), "lock file changed")
        self.spec = json.loads(lock.read_text())
        require(
            self.spec["version"] == 1
            and self.spec["queue"] == name
            and self.spec["folder"] == str(self.folder),
            "wrong queue location",
        )
        self.config = json.loads(config)
        self.lock_sha = sha
        require(self.db.execute("PRAGMA quick_check").fetchone() == ("ok",), "SQLite integrity check failed")
        self.reload_if_changed()

    @property
    def deviations(self):
        return [
            change
            for e in self.spec["experiments"]
            for change in e.get("configuration", {}).get("deviations", [])
        ]

    @property
    def deviations_accepted(self):
        receipt = self.folder / "configuration-accepted"
        return receipt.is_file() and not receipt.is_symlink() and receipt.read_text().strip() == self.lock_sha

    def accept_deviations(self, lease):
        self.check_lock(lease)
        write(self.folder / "configuration-accepted", self.lock_sha)

    def reload_if_changed(self):
        version = self.db.execute("PRAGMA data_version").fetchone()[0]
        if version == getattr(self, "version", None):
            return
        name = self.folder.name
        self.jobs = {
            k: json.loads(v)
            for k, v in self.db.execute("SELECT id,data FROM jobs WHERE queue=? ORDER BY rowid", (name,))
        }

        self.version = version
        expected = [e["id"] for e in self.spec["experiments"]]
        require(expected == list(self.jobs) == [e["id"] for e in self.config], "corrupt queue membership")
        for e in self.spec["experiments"]:
            j = self.jobs[e["id"]]
            require(
                isinstance(j.get("attempts"), list)
                and j["state"]
                in FINAL
                | {
                    "pending",
                    "preparing",
                    "building",
                    "warming",
                    "measuring",
                    "analyzing",
                    "cleaning",
                    "interrupted",
                    "checking",
                },
                "corrupt experiment state",
            )
            require(j["state"] != "pending" or not j["attempts"], "corrupt pending experiment")
            require((j["state"] == "skipped") == ("skip" in e), "invalid skipped experiment")
            if j["state"] in ("completed", "inconclusive"):
                require(
                    j["attempts"]
                    and [
                        r["label"]
                        for r in j["attempts"][-1]["runs"]
                        if r.get("valid") and not r["warm"] and not r.get("superseded")
                    ]
                    == e["order"],
                    "corrupt completed sequence",
                )

    def check_lock(self, lease):
        try:
            if not os.path.samestat(os.fstat(lease), paths.lease_path().lstat()):
                raise Halt("execution lease replaced")
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if digest(self.folder / "plan.lock.json") != self.lock_sha:
                raise Halt("locked queue changed")
        except OSError as exc:
            raise Halt(f"lost lease or unreadable plan · {exc}") from exc

    def display_state(self, key):
        job = self.jobs[key]
        if job["state"] == "pending" and any(j.get("stop") for j in self.jobs.values()):
            return "not reached"
        return job["state"]

    def status(self):
        done = sum(j["state"] in FINAL for j in self.jobs.values())
        print(f"{done} finished, {len(self.jobs) - done} remaining | {self.folder} | logs in raw/")
        remaining = estimate(self.spec, self.jobs)
        if remaining is not None:
            print(
                f"Estimated remaining time ~{remaining / 60:.1f} min from comparable experiments (approximate)"
            )
        for e in self.spec["experiments"]:
            k = e["id"]
            j = self.jobs[k]
            elapsed = sum(a.get("end", time.time()) - a["start"] for a in j["attempts"])
            print(
                k,
                self.display_state(k),
                j.get("step", ""),
                f"· experiment {elapsed:.0f}s",
                f"· stage {max(0, time.time() - j['stage_since']):.0f}s"
                if "stage_since" in j and j["state"] not in FINAL | {"interrupted", "pending"}
                else "",
                j.get("result", ""),
                j.get("stop", ""),
                flush=True,
            )
            failures = (
                [e["skip"]] if "skip" in e else [f for a in j["attempts"] for f in a.get("failures", [])]
            )
            failures = e.get("git_retries", []) + failures
            if failures:
                revisions = " / ".join(a.get("revision", "unresolved") for a in e["arms"].values())
                print("  ", revisions, "·", Path(e["report"]).name, flush=True)
                for item in failures:
                    print("  ", details(item), flush=True)
            for event in j.get("gpu_events", []):
                print("  ", event["classification"], event["arm"], event["number"], "·", event["decision"])
            if j["attempts"]:
                for note in j["attempts"][-1].get("checkpoint_events", []):
                    print("  ", note)

    def save(self, key, state, step="", *, cooldown=0, publish=None):
        j = self.jobs[key]
        now = time.time()
        if (state, step, len(j["attempts"])) != (j["state"], j.get("step", ""), j.get("stage_attempt")):
            j.update(stage_since=now, stage_attempt=len(j["attempts"]))
        j.update(state=state, step=step)
        if cooldown:
            j["cooldown_until"] = now + cooldown
        else:
            j.pop("cooldown_until", None)
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            if publish:
                require(state in ("completed", "inconclusive"), "cannot publish failed seed")
                if (
                    self.db.execute(
                        "UPDATE cache_seeds SET ready=1 WHERE id=? AND ready=0", (publish["id"],)
                    ).rowcount
                    != 1
                ):
                    raise Halt("missing staged seed")
                # Keep the first producer stable for all dependent queue jobs.
                j.setdefault("published_seed", publish)
            updated = self.db.execute(
                "UPDATE jobs SET data=? WHERE queue=? AND id=?",
                (json.dumps(j, allow_nan=False), self.folder.name, key),
            )
            if updated.rowcount != 1:
                raise Halt("missing queue state row")
        if self.refresh:
            self.refresh()
        else:
            done = sum(job["state"] in FINAL for job in self.jobs.values())
            extra = f"cooldown {cooldown}s" if cooldown else j.get("result", "")
            print(
                time.strftime("[%Y-%m-%d %H:%M:%S]"),
                key,
                state,
                step,
                extra,
                f"· experiment {sum(a.get('end', now) - a['start'] for a in j['attempts']):.0f}s",
                f"· {done}/{len(self.jobs)} finished",
                flush=True,
            )
            if j["attempts"] and j["attempts"][-1].get("failures"):
                print(details(j["attempts"][-1]["failures"][-1]), flush=True)
