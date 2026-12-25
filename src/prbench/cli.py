import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import yaml

from . import paths, queue_results, recovery, seeds, shared, title_data
from .config import cache_policy, load, require
from .execute import execute
from .live import idle
from .plan import clean_env, prerequisites
from .progress import watch
from .report import report
from .resources import clean
from .revisions import git, out, store_path
from .sizes import format_size
from .state import Halt, Queue, create, exclusive, has_queue, require_teardown
from .timing import timed, totals


def parse():
    p = argparse.ArgumentParser(prog="winmac-pr-bench", allow_abbrev=False)
    p.add_argument("--queue", help="select a saved queue ID instead of current")
    sub = p.add_subparsers(dest="command", required=True)
    check = sub.add_parser("doctor", help="check prerequisites and Rust without building or starting Wine")
    check.add_argument(
        "file", nargs="?", type=Path, help="check the toolchains pinned by this experiment YAML"
    )
    for name, description in (
        ("validate", "check a prepared experiment YAML"),
        ("plan", "import and lock explicit revisions from a prepared YAML"),
        ("run", "execute a prepared experiment YAML"),
    ):
        s = sub.add_parser(name, help=description, description=description)
        s.add_argument("file", type=Path, help="YAML with explicit baseline and candidate revisions")
    sub.add_parser("status").add_argument(
        "--watch", action="store_true", help="follow this queue every second until it stops"
    )
    for name in ("resume", "report"):
        sub.add_parser(name)
    sub.add_parser("retry").add_argument("experiment")
    recover = sub.add_parser("recover", help="revalidate a stopped GPU experiment and restart the sequence")
    recover.add_argument("experiment")
    recover.add_argument(
        "--check", action="store_true", help="audit retained preparation without Wine or gameplay"
    )
    recover.add_argument(
        "--accept-cli-update",
        action="store_true",
        help="allow changed CLI code with all other locked inputs intact",
    )
    cleanup = sub.add_parser("clean")
    cleanup.add_argument("--dry-run", action="store_true", help="estimate how much cleanup would remove")
    cleanup.add_argument("--verbose", action="store_true", help="show individual resources in the preview")
    cleanup.add_argument("--seeds", action="store_true", help="also remove unused saved cache seeds")
    cleanup.add_argument("--results", action="store_true", help="also remove results for all eligible queues")
    cleanup.add_argument(
        "-f", "--force", action="store_true", help="include seeds or results protected for resume or retry"
    )
    results = sub.add_parser("results").add_subparsers(dest="action", required=True)
    remove_results = results.add_parser("remove", help="remove generated results for one saved queue")
    remove_results.add_argument("id", metavar="QUEUE_ID")
    remove_results.add_argument(
        "--dry-run", action="store_true", help="estimate the size of the queue results"
    )
    remove_results.add_argument("--verbose", action="store_true", help="show individual files in the preview")
    remove_results.add_argument(
        "-f", "--force", action="store_true", help="include results needed to resume or retry"
    )
    seed = sub.add_parser("seed").add_subparsers(dest="action", required=True)
    seed.add_parser("list")
    seed.add_parser("inspect").add_argument("id")
    remove = seed.add_parser("remove")
    remove.add_argument("id")
    remove.add_argument("--dry-run", action="store_true")
    add = seed.add_parser("create", help="use the selected plan arm as source provenance")
    add.add_argument("name")
    add.add_argument("--source", type=Path, required=True)
    add.add_argument("--experiment", required=True)
    add.add_argument("--arm", choices=("A", "B"), required=True)
    add.add_argument("--allow-copy-fallback", action="store_true")
    args = p.parse_args()
    if args.command == "clean" and args.force and not (args.seeds or args.results):
        cleanup.error("--force requires --seeds or --results")
    if args.command == "results" and args.queue:
        remove_results.error("select the queue with QUEUE_ID")
    return args


def check_rust(directory, config=None):
    toolchain = tomllib.loads(config)["toolchain"] if config else {}
    channel = toolchain.get("channel", "")
    targets = {"x86_64-pc-windows-gnullvm", *toolchain.get("targets", [])}
    env = clean_env() | {"RUSTUP_AUTO_INSTALL": "0"}
    for command in ("cargo", "rustc"):
        version = out(command, "--version", cwd=directory, env=env, timeout=15)
        if channel and channel[0].isdigit():
            pinned = channel.split("-", 1)[0]
            require(
                version.split()[1] == pinned,
                f"{version} does not match pinned Rust {channel}. "
                f"Put Rustup's {command} proxy first on PATH.",
            )
        print(f"  {version}")
    for target in sorted(targets):
        libdir = Path(
            out("rustc", "--print", "target-libdir", "--target", target, cwd=directory, env=env, timeout=15)
        )
        require(
            any(libdir.glob("libstd-*.rlib")),
            f"effective Rust toolchain lacks {target}. Install it with rustup for {channel or 'the active toolchain'}.",
        )
        print(f"  Rust target {target} installed")


def doctor_rust(file):
    if file is None:
        pin = Path.cwd() / "rust-toolchain.toml"
        check_rust(Path.cwd(), pin.read_text() if pin.is_file() else None)
        return
    file = file.expanduser().resolve(strict=True)
    rows = load(file.read_text(), base=file.parent)
    pins = set()
    for row in rows:
        for arm in row["arms"].values():
            repo = arm.get("source_repo", row["repository"])
            source = Path(repo) if Path(repo).is_absolute() else store_path(paths.data_root(), repo)
            rev = arm["revision"]
            require(source.is_dir(), f"source {repo} is unavailable locally for the Rust check")
            commit = git(source, "rev-parse", "--verify", "--end-of-options", rev + "^{commit}")
            spec = git(source, "ls-tree", "--name-only", commit, "--", "rust-toolchain.toml")
            pins.add(git(source, "show", f"{commit}:rust-toolchain.toml") if spec else "")
    with tempfile.TemporaryDirectory() as scratch:
        directory = Path(scratch)
        pin = directory / "rust-toolchain.toml"
        for config in sorted(pins):
            if config:
                pin.write_text(config)
            check_rust(directory, config)


def doctor(experiment_file=None):
    m = paths.machine
    file = paths.config_path()
    print("Machine configuration", file if file.exists() else "defaults and environment")
    for key, value in m.snapshot().items():
        print(f"  {key} = {value if value is not None else 'auto'}")
    prerequisites()
    for root in (m.application_dir, m.cache_dir, paths.lease_path().parent):
        parent = root
        while not parent.exists():
            parent = parent.parent
        require(parent.is_dir() and os.access(parent, os.W_OK | os.X_OK), f"cannot write to {root}")
    source = m.data_dir / m.title_id
    title_data.read_settings(source)
    print("Title source", source)
    doctor_rust(experiment_file)
    print("Machine and Rust checks passed")


def seed_command(args):
    catalog = seeds.catalog()
    if args.action == "list":
        for key, s in catalog.items():
            print(
                key,
                s["name"],
                "available" if s["ready"] else "unpublished",
                s["arm"],
                s["revision"],
                s["identity"]["profile"],
                format_size(s["inventory"]["logical_bytes"]),
                "logical",
            )
        return
    if args.action == "inspect":
        require(args.id in catalog, "unknown seed ID")
        s = catalog[args.id]
        seeds.verify(s, contents=True)
        print(json.dumps(s, indent=2))
        return
    with exclusive():
        q = Queue(args.queue)
        paths.check_plan(q.spec)
        if args.action == "remove":
            require(args.id in catalog, "unknown seed ID")
            if not args.dry_run:
                idle()
            seeds.remove(q.db, catalog[args.id], args.dry_run)
            return
        cache_policy({"seed": args.name})
        require(
            len(args.name) != 32 or not all(c in "0123456789abcdef" for c in args.name),
            "seed name reserved for ID",
        )
        e = next((e for e in q.spec["experiments"] if e["id"] == args.experiment and "skip" not in e), None)
        require(e, "unknown source experiment")
        source = args.source.expanduser().absolute()
        idle()
        transfer = {}
        ref = seeds.freeze(
            q, e, args.arm, source, args.name, args.allow_copy_fallback, transfer, external=True
        )
        ref["transfer"] = transfer
        print(json.dumps(ref, indent=2))


def main():
    args = parse()
    mask = os.umask(0o077)
    cmd = args.command
    previous = paths.machine
    try:
        if cmd != "validate":
            paths.machine = paths.load_machine()
        if cmd == "doctor":
            doctor(args.file)
            return 0
        if cmd == "seed":
            seed_command(args)
            return 0
        if cmd in ("validate", "plan", "run"):
            require(not args.queue, "use resume with --queue")
            file = args.file.expanduser().resolve(strict=True)
            rows = load(file.read_text(), base=file.parent)
            if cmd == "validate":
                print(f"Valid configuration, {len(rows)} experiments")
                return 0
        if cmd == "status":
            q = Queue(args.queue, readonly=True)
            if args.watch:
                watch(q)
            else:
                q.status()
            return 0
        with exclusive() as lease:
            if cmd == "results":
                q = Queue(args.id, readonly=True)
                if not args.dry_run:
                    idle()
                size = queue_results.remove(q, args.dry_run, force=args.force, verbose=args.verbose)
                if args.dry_run:
                    print(f"Estimated total to remove: {format_size(size * 1024)}")
                return 0
            if cmd == "plan":
                q = create(rows)
                if any("skip" in e for e in q.spec["experiments"]):
                    report(q)
                print(json.dumps(q.spec, indent=2))
                print(q.folder / "plan.lock.json")
                return 0
            if cmd == "run":
                q = Queue() if has_queue() else None
                if not q or q.config != rows or any(j["attempts"] for j in q.jobs.values()):
                    q = create(rows)
                print("Locked plan", q.folder / "plan.lock.json", flush=True)
            else:
                q = Queue(args.queue)
            if cmd != "report":
                paths.check_plan(q.spec)
            if cmd == "recover":
                recovery.authorize(
                    q, args.experiment, lease, args.check, accept_cli_update=args.accept_cli_update
                )
                if args.check:
                    print("Offline audit only · Wine / Metal 4 health check still required")
                    return 0
                return execute(q, lease)
            if cmd == "clean":
                if not args.dry_run:
                    require_teardown(q)
                    idle()
                preview_kib = 0
                for e in q.spec["experiments"]:
                    j = q.jobs[e["id"]]
                    for i, a in enumerate(j["attempts"], 1):
                        with timed(a, "cleanup"):
                            records = clean(q, e, i, args.dry_run, verbose=not args.dry_run or args.verbose)
                        if args.dry_run:
                            sizes = {Path(record["path"]): record["KiB"] for record in records}
                            for record in records:
                                if record["action"] == "remove":
                                    preview_kib += record["KiB"]
                                    if record["resource"] == "worktree":
                                        # du includes target, which is either counted separately or kept.
                                        preview_kib -= sizes.get(Path(record["path"]) / "target", 0)
                        elif records:
                            cp = j.get("checkpoint")
                            if cp and cp["generation"] == i:
                                cp["retired"] = True
                            a.setdefault("cleanup", []).extend(records)
                            a["phase_totals"] = totals(a)
                            q.save(e["id"], j["state"], j.get("step", ""))
                preview_kib += shared.clean(q, args.dry_run, verbose=args.verbose)
                if args.seeds:
                    preview_kib += seeds.clean(q.db, args.dry_run, force=args.force, verbose=args.verbose)
                if args.results:
                    preview_kib += queue_results.clean(
                        q.db, args.dry_run, force=args.force, verbose=args.verbose
                    )
                if args.dry_run:
                    print(f"Estimated total to remove: {format_size(preview_kib * 1024)}")
                if args.dry_run or args.results:
                    return 0
            if cmd in ("clean", "report"):
                report(q)
                return 0
            if cmd == "retry" and q.jobs.get(args.experiment, {}).get("state") == "skipped":
                # No runnable revision was locked. Keep the original plan immutable.
                row = next(row for row in q.config if row["id"] == args.experiment)
                q = create([row])
                print("New one-experiment plan", q.folder, flush=True)
                return execute(q, lease)
            return execute(q, lease, getattr(args, "experiment", None))
    except KeyboardInterrupt:
        print(
            "Stopped watching." if cmd == "status" else "Interrupted. Use resume to continue.",
            file=sys.stderr,
        )
        return 130
    except (
        ValueError,
        Halt,
        OSError,
        subprocess.SubprocessError,
        sqlite3.Error,
        yaml.YAMLError,
        TypeError,
        IndexError,
        KeyError,
    ) as exc:
        print(f"{cmd} stopped: {exc}", file=sys.stderr)
        return 2
    finally:
        paths.machine = previous
        os.umask(mask)
