"""Manage only directories created by this queue. Never follow a cleanup symlink."""

import os
import shutil
import uuid
from pathlib import Path

from . import paths, title_data
from .config import require
from .revisions import git, out
from .sizes import format_size


def boundary(q, path):
    trees = q.folder.parents[1] / "worktrees" / q.folder.name
    caches = paths.machine.cache_dir / ("pr-bench-" + q.folder.name)
    base = trees if path.is_relative_to(trees) else caches
    require(
        path != base
        and path.is_relative_to(base)
        and path.resolve() == path
        and path.stat().st_dev == base.stat().st_dev,
        f"unsafe resource path {path}",
    )


def own(q, path):
    boundary(q, path)
    token = uuid.uuid4().hex
    with (path / ".pr-bench-owner").open("x") as f:
        f.write(token)
    st = path.stat()
    q.db.execute(
        "INSERT INTO owned VALUES(?,?,?,?,?)", (q.folder.name, str(path), st.st_dev, st.st_ino, token)
    )


def verify(q, path):
    boundary(q, path)
    row = q.db.execute(
        "SELECT dev,inode,token FROM owned WHERE queue=? AND path=?", (q.folder.name, str(path))
    ).fetchone()
    st = path.stat()
    tag = path / ".pr-bench-owner"
    require(
        row
        and row[:2] == (st.st_dev, st.st_ino)
        and tag.is_file()
        and not tag.is_symlink()
        and tag.read_text() == row[2],
        f"unowned resource {path}",
    )


def prepare(q, arm):
    tree, cache = Path(arm["tree"]), Path(arm["cache"])
    store = Path(arm["store"])
    require(
        tree.resolve() == tree and cache.resolve() == cache and store.resolve() == store,
        "unsafe work, cache or repository path",
    )
    require(store.parent == q.folder.parents[1] / "repositories", "unexpected repository")
    require(
        not (tree.parent / "data").is_relative_to(Path(arm["title_data"]["source"])),
        "shared title data overlap",
    )
    require(
        tree.is_relative_to(q.folder.parents[1] / "worktrees" / q.folder.name)
        and cache.is_relative_to(paths.machine.cache_dir / ("pr-bench-" + q.folder.name)),
        "foreign resource root",
    )
    tree.parent.mkdir(parents=True)
    cache.mkdir(parents=True)
    own(q, cache)
    git(store, "worktree", "add", "-q", "--detach", str(tree), arm["revision"])
    own(q, tree)
    (tree / "target").mkdir()
    own(q, tree / "target")
    data = tree.parent / "data"
    data.mkdir(mode=0o700)
    own(q, data)
    title_data.prepare(arm, data)


def clean(q, e, index, dry=False, records=None, *, verbose=True):
    # Reconstruct paths from the locked job and ordinal, never from runner output.
    policy = e["cleanup"]
    if records is None:
        records = []
    for key in "AB":
        tree, cache = paths.arm_paths(q.folder, e["id"], index, key)
        base = tree.parent
        store = Path(e["arms"][key]["store"])
        require(
            store.resolve() == store and store.parent == q.folder.parents[1] / "repositories",
            "unexpected repository",
        )
        target = tree / "target"
        rejected = [(p, policy["shader_caches"]) for p in cache.parent.glob(key + ".rejected-*")]
        rejected.extend((p, policy["build_artifacts"]) for p in base.glob("target.rejected-*"))
        for path, enabled in (
            (base / "data", True),
            *rejected,
            (cache, policy["shader_caches"]),
            (target, policy["build_artifacts"]),
            (tree, policy["worktrees"]),
        ):
            if not path.exists() and not path.is_symlink():
                continue
            verify(q, path)
            if path == tree and target.exists():
                verify(q, target)
            size = int(out("du", "-sk", path).split()[0])
            rec = {
                "resource": {target: "build", tree: "worktree", base / "data": "data"}.get(
                    path, "build" if path.parent == base else "cache"
                ),
                "arm": key,
                "path": str(path),
                "KiB": size,
                "action": "remove" if enabled else "keep",
            }
            if path == cache:
                rec["logical_bytes"] = sum(
                    (Path(folder) / name).lstat().st_size
                    for folder, _, files in os.walk(path)
                    for name in files
                )
            records.append(rec)
            if verbose and not q.refresh:
                action = ("Would remove" if dry else "Removing") if enabled else "Keep"
                usage = f"{format_size(size * 1024)} allocated (du)"
                if "logical_bytes" in rec:
                    usage += f" · {format_size(rec['logical_bytes'])} logical"
                print(f"{action} · {key} {rec['resource']} · {usage} · {path}", flush=True)
            if dry or not enabled:
                continue
            before = shutil.disk_usage(path.parent).free
            if path == base / "data":
                crash = path / paths.machine.title_id / "crashes.log"
                if crash.exists() or crash.is_symlink():
                    require(
                        crash.resolve() == crash and crash.is_file() and crash.stat().st_nlink == 1,
                        "unsafe crash log",
                    )
                    evidence = q.folder / "raw" / e["id"] / str(index) / f"{key}-crashes.log"
                    require(evidence.resolve() == evidence, "unsafe crash evidence path")
                    if not evidence.exists():
                        with crash.open("rb") as source, evidence.open("xb") as dest:
                            shutil.copyfileobj(source, dest)
                    require(evidence.read_bytes() == crash.read_bytes(), "crash evidence changed")
                    rec["crash_log"] = str(evidence)
            if path == tree:
                require(
                    git(tree, "rev-parse", "--git-common-dir") == str(store)
                    and git(tree, "rev-parse", "HEAD") == e["arms"][key]["revision"],
                    "worktree identity changed",
                )
                if target.exists():
                    require(
                        not policy["build_artifacts"] and not (base / "retained").exists(),
                        "unexpected target",
                    )
                    target.rename(base / "retained")
                    rec["retained"] = str(base / "retained")
                git(store, "worktree", "remove", "--force", tree)
            else:
                require(shutil.rmtree.avoids_symlink_attacks, "safe directory removal unavailable")
                shutil.rmtree(path)
            rec["action"] = "removed"
            rec["free_bytes_delta"] = shutil.disk_usage(path.parent).free - before
    return records


def quarantine(q, cache, attempt):
    """Retain rejected bytes outside the runner's search path until normal cleanup."""
    verify(q, cache)
    parent = cache.parent.parent if cache.name == "target" else cache.parent
    held = parent / (cache.name + ".rejected-" + uuid.uuid4().hex)
    if held.exists() or held.is_symlink():
        raise ValueError("unsafe quarantine path")
    cache.rename(held)
    q.db.execute("UPDATE owned SET path=? WHERE queue=? AND path=?", (str(held), q.folder.name, str(cache)))
    verify(q, held)
    attempt.setdefault("quarantined", []).append(str(held))
    cache.mkdir(mode=0o700)
    own(q, cache)
