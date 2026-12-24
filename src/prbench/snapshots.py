"""Copy native cache artifacts verbatim. No shader keys or readiness metadata."""

import ctypes
import errno
import hashlib
import os
import shutil
import stat
import sys
import time
from functools import cache
from pathlib import Path

from .config import require
from .failures import Halt

UNSUPPORTED = {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV}


@cache
def _native_clone():
    clone = ctypes.CDLL(None, use_errno=True).clonefile
    clone.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
    return clone


def clonefile(src, dst):
    # cp -c can silently fall back to copying. Ask Darwin directly instead.
    if sys.platform != "darwin":
        raise OSError(errno.ENOTSUP, "clonefile requires macOS")
    if _native_clone()(os.fsencode(src), os.fsencode(dst), 8):  # CLONE_NOFOLLOW_ANY
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(src))


def safe_dir(path):
    if not path.is_absolute() or path.resolve() != path or not path.is_dir():
        raise Halt(f"unsafe cache directory {path}")


def artifacts(source, *, strict=False):
    """Map artifacts from one unified benchmark cache directory."""
    safe_dir(source)
    files = {}
    device = source.stat().st_dev

    def walk(folder):
        for item in folder.iterdir():
            rel = item.relative_to(source)
            st = item.lstat()
            if st.st_dev != device or not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                raise Halt(f"unsafe cache entry {item}")
            part = rel.parts[0]
            allowed = (
                part == "shaders"
                or part.startswith("metal-cache-")
                or rel.as_posix() in ("pipelines", "early-pipelines.txt", "pipelines/early-pipelines.txt")
            )
            if (
                not allowed
                or item.name.startswith(".")
                or item.name.endswith((".done", ".tmp"))
                or ".tmp." in item.name
            ):
                if strict:
                    raise Halt(f"unexpected seed entry {item}")
                continue
            if stat.S_ISDIR(st.st_mode):
                walk(item)
            else:
                if strict and st.st_nlink != 1:
                    raise Halt(f"linked seed file {item}")
                require(rel not in files, f"duplicate cache entry {rel}")
                files[rel] = (item, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    walk(source)
    require(
        any(info[2] > 0 for info in files.values()),
        f"expected reusable artifacts in a unified benchmark cache at {source}",
    )
    return files


def inventory(files):
    # Content manifest protects the whole snapshot, independent of WinMac's keys.
    digest = hashlib.sha256()
    namespaces = set()
    size = 0
    for rel, (path, inode, length, *_) in sorted(files.items()):
        with path.open("rb") as stream:
            require(os.fstat(stream.fileno()).st_ino == inode, "seed file replaced")
            value = hashlib.file_digest(stream, "sha256").digest()
        digest.update(os.fsencode(rel) + b"\0" + value)
        size += length
        if rel.parts[0].startswith("metal-cache-"):
            namespaces.add(rel.parts[0])
        elif rel.parts[0] == "shaders" and len(rel.parts) >= 3:
            namespaces.add(str(Path(*rel.parts[:2])))
    return {
        "sha256": digest.hexdigest(),
        "files": len(files),
        "logical_bytes": size,
        "namespaces": sorted(namespaces),
    }


def duplicate(source, dest, fallback, record, *, expected=None):
    """Both destinations are newly created under the caller's verified ownership."""
    start = time.monotonic()
    record.update(status="cloning", cloned=0, copied=0)
    try:
        safe_dir(dest)
        if source == dest or source in dest.parents or dest in source.parents:
            raise Halt("overlapping cache roots")
        if any(p.name != ".pr-bench-owner" for p in dest.iterdir()):
            raise Halt(f"refusing nonempty cache destination {dest}")
        before = artifacts(source, strict=expected is not None)
        device = source.stat().st_dev
        dirs = {dest}
        copy = False
        for rel, (path, inode, length, *_) in before.items():
            target = dest / rel
            if target.parent not in dirs:
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                safe_dir(target.parent)
                dirs.add(target.parent)
            if not copy:
                try:
                    clonefile(path, target)
                except OSError as exc:
                    if exc.errno not in UNSUPPORTED or not fallback:
                        raise
                    if shutil.disk_usage(dest).free < 10 * 2**30 + sum(row[2] for row in before.values()):
                        raise Halt("copy fallback would breach the 10 GiB reserve") from exc
                    record["fallback"] = str(exc)
                    copy = True
            if copy:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as src, target.open("xb") as dst:
                    if not os.path.samestat(os.fstat(src.fileno()), path.lstat()):
                        raise Halt("source changed during copy")
                    shutil.copyfileobj(src, dst, 1024 * 1024)
            st = target.lstat()
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_nlink != 1
                or st.st_size != length
                or (st.st_dev == device and st.st_ino == inode)
            ):
                raise Halt(f"invalid cache copy {target}")
            target.chmod(0o600)
            record["copied" if copy else "cloned"] += 1
        require(
            before == artifacts(source, strict=expected is not None),
            "cache changed while cloning",
        )
        result = inventory(artifacts(dest))
        require(result["files"] == len(before), "incomplete cache copy")
        if expected is not None and result != expected:
            raise Halt("locked seed content changed")
        record.update(status="copied" if copy else "cloned", logical_bytes=result["logical_bytes"])
        return result
    except (ValueError, OSError, Halt) as exc:
        record.update(status="failed", error=str(exc))
        if isinstance(exc, OSError) and exc.errno in UNSUPPORTED:
            raise ValueError(f"copy-on-write unavailable, allow_copy_fallback required · {exc}") from exc
        raise
    finally:
        record["seconds"] = time.monotonic() - start
