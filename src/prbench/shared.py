"""Queue-private build outputs and validated preparation snapshots."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tomllib
import uuid
from pathlib import Path

from . import cache_stats, paths, resources, snapshots
from .config import WORKLOAD, require
from .evidence import verify_retained_metal
from .plan import clean_env, digest
from .revisions import git, out
from .sizes import format_size

WINDOWS = "x86_64-pc-windows-gnullvm"
PRIVATE_ENV = {
    "WINMAC_CACHE_DIR",
    "WINMAC_METAL_CACHE",
    "WINMAC_DATA_DIR",
    "WINMAC_CONFIG",
    "CARGO_TARGET_DIR",
}
# These controls select runtime rendering, including shader variants, without
# changing the stock executable or bridge build. Keep unclassified overrides.
RUNTIME_ONLY = (WORKLOAD - {"WINMAC_SET", "WINMAC_FSR4"}) | {
    "WINMAC_CONSERVATIVE_GRID",
    "WINMAC_CONSERVATIVE_GRID_LAYERS",
}


def key(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def environment(arm):
    return {name: value for name, value in arm["env"].items() if name not in PRIVATE_ENV}


def build_contract(e, arm):
    return {
        "revision": arm["revision"],
        "runtime": arm["runtime"],
        "target": WINDOWS,
        "native_helper": arm.get("native_helper", False),
        "parallel": bool(e.get("build_jobs")),
        "compiler_input": arm.get("compiler_input"),
        "env": {name: value for name, value in environment(arm).items() if name not in RUNTIME_ONLY},
    }


def build_arm(arm):
    if not supported(arm):
        return arm
    return arm | {"env": {name: value for name, value in arm["env"].items() if name not in RUNTIME_ONLY}}


def installation(root):
    """Identify local installed inputs, including in-place updates and symlink replacements."""
    root = root.resolve(strict=True)
    pending = {root}
    seen = set()
    rows = []
    while pending:
        base = min(pending)
        pending.remove(base)
        seen.add(base)
        inputs = [base, *sorted(base.rglob("*"))] if base.is_dir() else [base]
        for path in inputs:
            st = path.lstat()
            row = [str(path), st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
            if path.is_symlink():
                row.append(os.readlink(path))
                dest = path.resolve()
                if dest.exists() and not dest.is_relative_to(base):
                    require(dest not in base.parents and dest != dest.parent, "recursive tool installation")
                    if dest not in seen:
                        pending.add(dest)
            rows.append(row)
    return key(rows)


def runtime_inputs(arm):
    wine = Path(arm["env"]["WINE"])
    return {
        "wine": installation(wine.parent.parent),
        "wine_binary": digest(wine),
        "converter": digest(Path(arm["env"]["WINMAC_MSC_LIB"])),
    }


def supported(arm):
    return (
        arm["runtime"] == "rosetta"
        and arm["env"].get("BRIDGE_DIR") == "metal"
        and arm.get("reuse_windows_build")
        and arm.get("compiler_input")
        and arm["env"].get("WINMAC_ARM64EC", "0") == "0"
    )


def build_key(e, arm):
    """Fingerprint the stock locked Cargo/Metal build, or decline reuse."""
    try:
        if not supported(arm):
            return None
        tree = Path(arm["tree"])
        env = clean_env()
        home = Path(env["HOME"])
        cargo_home = home / ".cargo"
        # Arbitrary source replacements, wrappers, and workspace-external
        # paths are outside the stock build contract.
        for folder in (cargo_home, *(p / ".cargo" for p in tree.parents)):
            require(
                not any((folder / n).exists() for n in ("config", "config.toml")), "external Cargo config"
            )
        tracked = git(tree, "ls-files", "--stage").splitlines()
        require(
            not any(row.startswith(("120000 ", "160000 ")) for row in tracked),
            "linked or nested build inputs",
        )
        for name in git(tree, "ls-files").splitlines():
            if Path(name).name != "Cargo.toml":
                continue
            manifest = tree / name
            require(manifest.resolve() == manifest, "linked Cargo manifest")

            def local_paths(node, base):
                if isinstance(node, dict):
                    for name, value in node.items():
                        if name == "path" and isinstance(value, str):
                            require((base / value).resolve().is_relative_to(tree), "external Cargo path")
                        else:
                            local_paths(value, base)
                elif isinstance(node, list):
                    for item in node:
                        local_paths(item, base)

            local_paths(tomllib.loads(manifest.read_text()), manifest.parent)
        compiler = Path(shutil.which("x86_64-w64-mingw32-gcc", path=env["PATH"]) or "")
        require(compiler.is_absolute(), "missing Windows bridge compiler")
        rustc = Path(out("rustup", "which", "rustc", cwd=tree, env=env))
        cargo = Path(out("rustup", "which", "cargo", cwd=tree, env=env))
        sdk = Path(out("xcrun", "--sdk", "macosx", "--show-sdk-path", env=env))
        clang = Path(out("xcrun", "--find", "clang", env=env))
        roots = [
            rustc.parent.parent / "lib",
            *(Path(arm["env"][key]) for key in ("LLVM_PREFIX", "LLD_PREFIX", "MINGW_PREFIX")),
            sdk,
        ]
        return key(
            {
                "contract": build_contract(e, arm),
                "runtime": runtime_inputs(arm),
                "path": env["PATH"],
                "toolchain": [
                    str(rustc),
                    digest(rustc),
                    digest(cargo),
                    digest(clang),
                    str(compiler),
                    digest(compiler),
                ],
                "inputs": [installation(p) for p in roots],
                "dxc": digest(Path(arm["compiler_input"])),
            }
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def offline_key(q, e, a, build):
    try:
        game = Path(a["game"])
        return key(
            {
                "queue_plan": q.lock_sha,
                "build": relative_build(a, build),
                "game": [installation(game), installation(game.parent)],
                "runtime": runtime_inputs(a),
                "architecture": a["runtime"],
                "revision": a["revision"],
                "env": environment(a),
                "seed": q.jobs[e["id"]].get("seed_lock", e["cache"].get("locked")),
                "cache_mode": e["cache"]["mode"],
                "prewarm_jobs": e["prewarm_jobs"],
            }
        )
    except (KeyError, OSError, ValueError):
        return None


def preparation_key(q, e, a, build, *, offline=None):
    offline = offline or offline_key(q, e, a, build)
    if not offline:
        return None
    try:
        track = {
            name: e.get(name)
            for name in (
                "route",
                "track",
                "passes",
                "profile",
                "drawable",
                "pipeline_quiet_seconds",
                "pipeline_timeout_seconds",
                "duration",
            )
        }
        return key(
            {
                "offline": offline,
                "title_data": a["title_data"],
                "checks": a["checks"],
                "track": track,
            }
        )
    except (KeyError, OSError, ValueError):
        return None


def relative_build(arm, build):
    target = Path(arm["tree"]) / "target"
    return {str(Path(path).relative_to(target)): value for path, value in build.items()}


def root(q, kind):
    parent = (
        paths.arm_paths(q.folder, "shared", 1, "A")[1].parents[2]
        if kind in ("offline", "baseline")
        else q.folder.parents[1] / "worktrees" / q.folder.name
    )
    return parent / "shared" / kind


def directory(q, kind, ref):
    require(re.fullmatch(r"[a-f0-9]{32}", ref["id"]), "invalid shared snapshot ID")
    folder = root(q, kind) / ref["id"]
    resources.verify(q, folder)
    return folder


def allocate(q, kind):
    folder = root(q, kind) / uuid.uuid4().hex
    require(folder.resolve() == folder, "unsafe shared snapshot path")
    folder.mkdir(parents=True)
    resources.own(q, folder)
    return folder


def transfer(source, target, *, fallback=True):
    """Clone to an independent inode, with byte copy for build outputs if needed."""
    require(
        source.resolve() == source and source.is_file(),
        f"unsafe shared input {source}",
    )
    require(target.resolve() == target and not target.exists(), f"unsafe shared output {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    cloned = True
    try:
        snapshots.clonefile(source, target)
    except OSError as exc:
        if exc.errno not in snapshots.UNSUPPORTED or not fallback:
            raise
        cloned = False
        with source.open("rb") as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst)
    target.chmod(source.stat().st_mode & 0o700)
    require(
        target.stat().st_nlink == 1 and not os.path.samestat(source.stat(), target.stat()),
        "linked shared artifact",
    )
    return cloned


def candidates(q, field, fingerprint, kind):
    for name, job in q.jobs.items():
        for attempt in reversed(job["attempts"]):
            refs = attempt.get(field, {})
            if (
                (ref := refs.get(fingerprint))
                and ref["id"] not in job.get("rejected_baselines", [])
                and (root(q, kind) / ref["id"]).exists()
            ):
                yield name, ref


def extra_outputs(arm):
    target = Path(arm["tree"]) / "target"
    outputs = {}
    for root in (target / arm["env"]["BRIDGE_DIR"], target / "shader-replace"):
        if not root.exists():
            continue
        snapshots.safe_dir(root)
        for folder, dirs, files in os.walk(root):
            for name in dirs:
                snapshots.safe_dir(Path(folder) / name)
            for name in files:
                source = Path(folder) / name
                if name == ".winmac-bridge-inputs":
                    continue
                require(source.resolve() == source and source.is_file(), "unsafe build output")
                outputs[str(source)] = digest(source)
    helper = target / "dxc-d3dmetal"
    if helper.exists():
        require(helper.resolve() == helper and helper.is_file(), "unsafe DXC helper")
        outputs[str(helper)] = digest(helper)
    return outputs


def publish_build(q, arm, build, fingerprint, attempt):
    target = Path(arm["tree"]) / "target"
    resources.verify(q, target)
    outputs = relative_build(arm, build)
    snapshot = allocate(q, "build")
    for name, sha in outputs.items():
        dest = snapshot / name
        transfer(target / name, dest)
        require(digest(dest) == sha, "build changed while snapshotting")
        dest.chmod(dest.stat().st_mode & 0o500)
    attempt.setdefault("shared_builds", {})[fingerprint] = {"id": snapshot.name, "files": outputs}


def restore_build(q, e, k, fingerprint, attempt, live):
    if not fingerprint:
        return None
    arm = e["arms"][k]
    target = Path(arm["tree"]) / "target"
    resources.verify(q, target)
    for producer, ref in candidates(q, "shared_builds", fingerprint, "build"):
        snapshot = directory(q, "build", ref)
        installed = []
        try:
            for name, sha in ref["files"].items():
                dest = target / name
                src = snapshot / name
                require(
                    src.is_relative_to(snapshot) and dest.is_relative_to(target), "invalid shared build path"
                )
                transfer(src, dest)
                installed.append(dest)
                require(digest(dest) == sha, "shared build checksum changed")
                dest.chmod(dest.stat().st_mode | 0o200)
                os.utime(dest, None)
            result = live.verify(e, arm)
            require(relative_build(arm, result) == ref["files"], "relocated build outputs changed")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            for path in reversed(installed):
                path.unlink()
            attempt["build_reuse"][k] = {"status": "rebuild", "reason": str(exc)}
            continue
        attempt["build_reuse"][k] = {
            "status": "reused",
            "source": producer,
            "fingerprint": fingerprint,
            "verified": True,
        }
        return result
    return None


def publish_baseline(q, e, attempt, entry, fingerprint):
    source, folder, inventory, info = publish_cache(q, e, attempt, "baseline")
    marker = source / ".bench-warm.json"
    require(marker.is_file() and marker.resolve() == marker, "missing validated warm marker")
    cloned = transfer(marker, folder / "marker", fallback=e["cache"]["allow_copy_fallback"])
    info["cloned" if cloned else "copied"] += 1
    (folder / "marker").chmod(0o400)
    attempt.setdefault("shared_baseline", {})[fingerprint] = {
        "id": folder.name,
        "inventory": inventory,
        "marker": digest(folder / "marker"),
        "evidence": {
            k: entry[k]
            for k in (
                "validated",
                "score_digest",
                "offline",
                "warmup",
                "geometry",
                "settings",
                "activation",
                "pipeline_waits",
                "backend",
            )
        },
    }


def publish_cache(q, e, attempt, kind):
    source = Path(e["arms"]["A"]["cache"])
    resources.verify(q, source)
    folder = allocate(q, kind)
    dest = folder / "data"
    dest.mkdir()
    info = attempt.setdefault(kind + "_snapshot", {})
    inventory = snapshots.duplicate(source, dest, e["cache"]["allow_copy_fallback"], info)
    for file in dest.rglob("*"):
        if file.is_file():
            file.chmod(0o400)
    return source, folder, inventory, info


def publish_offline(q, e, attempt, record, fingerprint):
    require(record.get("offline_valid"), "missing verified offline prewarm")
    stats = record["prewarm_stats"]
    cache_stats.validate(stats)
    _, folder, inventory, _ = publish_cache(q, e, attempt, "offline")
    attempt.setdefault("shared_offline", {})[fingerprint] = {
        "id": folder.name,
        "inventory": inventory,
        "stats": stats,
    }


def restore_offline(q, e, attempt, entry, fingerprint, *, replace=False):
    from .checkpoints import seal

    dest = Path(e["arms"]["A"]["cache"])
    resources.verify(q, dest)
    for producer, ref in candidates(q, "shared_offline", fingerprint, "offline"):
        folder = directory(q, "offline", ref)
        info = {}
        try:
            cache_stats.validate(ref["stats"])
            if replace and any(p.name != ".pr-bench-owner" for p in dest.iterdir()):
                resources.quarantine(q, dest, attempt)
            snapshots.duplicate(
                folder / "data", dest, e["cache"]["allow_copy_fallback"], info, expected=ref["inventory"]
            )
            entry.update(
                offline=ref["stats"], ready=False, reuse_offline=True, initialized=True, cache=seal(dest)
            )
        except (OSError, ValueError) as exc:
            if any(p.name != ".pr-bench-owner" for p in dest.iterdir()):
                resources.quarantine(q, dest, attempt)
            attempt.setdefault("checkpoint_events", []).append(f"A offline snapshot rejected · {exc}")
            continue
        attempt.setdefault("cache_reuse", {})["A"] = info | {
            "source": producer,
            "preparation": "offline",
            "fingerprint": fingerprint,
        }
        return True
    return False


def evidence(q, producer, entry, arm):
    score = Path(entry["validated"]) / "score.json"
    require(
        score.resolve() == score and score.is_relative_to(q.folder / "raw" / producer),
        "foreign shared preparation evidence",
    )
    require(digest(score) == entry["score_digest"], "shared preparation evidence changed")
    data = json.loads(score.read_text())
    require(data["cache"]["warm"] and not data["cache"]["cold_reasons"], "shared preparation was cold")
    require(all(c["passed"] for c in entry["activation"]), "shared preparation failed activation")
    return verify_retained_metal(entry, q.folder / "raw" / producer, arm)


def restore_baseline(q, e, attempt, entry, fingerprint):
    from .checkpoints import seal

    arm = e["arms"]["A"]
    dest = Path(arm["cache"])
    resources.verify(q, dest)
    for producer, ref in candidates(q, "shared_baseline", fingerprint, "baseline"):
        folder = directory(q, "baseline", ref)
        info = attempt.setdefault("cache_reuse", {}).setdefault("A", {})
        try:
            backend = evidence(q, producer, ref["evidence"], arm)
            marker = folder / "marker"
            require(
                marker.resolve() == marker and digest(marker) == ref["marker"], "shared warm marker changed"
            )
            snapshots.duplicate(
                folder / "data", dest, e["cache"]["allow_copy_fallback"], info, expected=ref["inventory"]
            )
            cloned = transfer(
                folder / "marker", dest / ".bench-warm.json", fallback=e["cache"]["allow_copy_fallback"]
            )
            info["cloned" if cloned else "copied"] += 1
            (dest / ".bench-warm.json").chmod(0o600)
            require(digest(dest / ".bench-warm.json") == ref["marker"], "shared warm marker changed")
            entry.update(
                ref["evidence"],
                initialized=True,
                backend=backend,
                ready=True,
                cache=seal(dest),
                shared=producer,
                preparation_fingerprint=fingerprint,
            )
        except (OSError, ValueError) as exc:
            if any(p.name != ".pr-bench-owner" for p in dest.iterdir()):
                resources.quarantine(q, dest, attempt)
            attempt["cache_reuse"].pop("A")
            attempt.setdefault("checkpoint_events", []).append(f"A shared preparation rejected · {exc}")
            continue
        info.update(source=producer, preparation="reused", fingerprint=fingerprint)
        return True
    return False


def clean(q, dry, *, verbose=True):
    # Private attempt cleanup never visits shared roots. An explicit clean may
    # release them after every job reaches a terminal state.
    from .state import FINAL

    if any(j["state"] not in FINAL for j in q.jobs.values()):
        return 0
    preview_kib = 0
    for kind, flag in (
        ("build", "build_artifacts"),
        ("offline", "shader_caches"),
        ("baseline", "shader_caches"),
    ):
        if any(not e["cleanup"][flag] for e in q.spec["experiments"] if "skip" not in e):
            continue
        folder = root(q, kind)
        for (name,) in q.db.execute("SELECT path FROM owned WHERE queue=?", (q.folder.name,)).fetchall():
            path = Path(name)
            if path.parent != folder or not path.exists():
                continue
            resources.verify(q, path)
            require(shutil.rmtree.avoids_symlink_attacks, "safe directory removal unavailable")
            if dry:
                size = int(out("du", "-sk", path).split()[0])
                preview_kib += size
                if verbose:
                    print(
                        f"Would remove · shared {kind} · {format_size(size * 1024)} allocated (du) · {path}"
                    )
            else:
                print("Removing", "shared", kind, path)
                shutil.rmtree(path)
                q.db.execute("DELETE FROM owned WHERE path=? AND queue=?", (name, q.folder.name))
    return preview_kib
