"""Remove generated queue reports and raw evidence while keeping queue state."""

import shutil

from .config import require
from .revisions import out
from .sizes import format_size
from .state import Queue


def _protected(q):
    return any(job["state"] not in {"completed", "inconclusive", "skipped"} for job in q.jobs.values())


def _remove(q, dry, verbose):
    raw = q.folder / "raw"
    paths = [q.folder / "summary.md", q.folder / "results.json"]
    paths.extend(q.folder / f"{key}-results.md" for key in q.jobs)
    paths.append(raw)
    present = []
    for path in paths:
        require(path.parent == q.folder and not path.is_symlink(), f"unsafe queue results path {path}")
        if path.exists():
            require(path.is_dir() if path == raw else path.is_file(), f"unexpected queue results path {path}")
            present.append(path)
    if not dry and raw in present:
        require(shutil.rmtree.avoids_symlink_attacks, "safe directory removal unavailable")

    preview_kib = 0
    for path in present:
        if dry:
            size = int(out("du", "-sk", path).split()[0])
            preview_kib += size
            if verbose:
                print(
                    f"Would remove · queue {q.folder.name} · {format_size(size * 1024)} allocated (du) · {path.name}"
                )
        elif path == raw:
            shutil.rmtree(path)
        else:
            path.unlink()
    if not dry and present:
        print(f"Removed results for queue {q.folder.name}")
    return preview_kib


def remove(q, dry, *, force=False, verbose=False):
    require(force or not _protected(q), f"queue {q.folder.name} still has jobs that can resume or retry")
    return _remove(q, dry, verbose)


def clean(db, dry, *, force=False, verbose=False):
    preview_kib = 0
    for (name,) in db.execute("SELECT id FROM queues ORDER BY rowid").fetchall():
        q = Queue(name, readonly=True)
        try:
            if not force and _protected(q):
                if verbose or not dry:
                    print(f"Keep · queue {name} · jobs can resume or retry")
                continue
            preview_kib += _remove(q, dry, verbose)
        finally:
            q.db.close()
    return preview_kib
