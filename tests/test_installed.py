"""Drive an installed console script in a synthetic HOME from two unrelated folders."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from prbench.paths import DATABASE
from prbench.revisions import git, out
from prbench.sizes import format_size

TESTS = Path(__file__).resolve().parent
CLI = os.environ.get("TEST_PR_BENCH_CLI", str(Path(sys.executable).with_name("winmac-pr-bench")))

# Only this test process gets the fixture hook. Child tools use their own
# sanitized environment and the fake home has no live launcher or game.
CONTROLS = """
import contextlib
from pathlib import Path
from prbench import cli, execute, gpu, live, seeds, shared

# Live boundaries use synthetic OS state. Builds and the runner still spawn
# child processes using their ordinary argv, worktrees and sanitized env.
live.idle = execute.idle = cli.idle = gpu.idle = lambda *args: {
    "wine_idle": True, "processes_clear": True, "agx_bytes": 0
}
live.power = lambda: "AC"
live.thermal = lambda: 0
live.time.sleep = lambda seconds: None
execute.session = lambda live: contextlib.nullcontext()
gpu.kernel = lambda *args: dict(count=0, probe_visible=True)
gpu.probe = lambda live, arm, root, event: event.update(token="fixture", readback=True)

if (Path.home() / "exercise-shared").exists():
    seeds.capacity = lambda: False
    shared.build_key = lambda e, arm: shared.key(shared.build_contract(e, arm) | {"fixture_tools": "v1"})
    original = live.Live.launch
    offline = live.Live.prewarm

    def launch(self, e, arm, record, build):
        trigger = Path.home() / "interrupt-once"
        if e["id"] == "second" and record["label"] == "B-prep1" and trigger.exists():
            trigger.unlink()
            raise KeyboardInterrupt
        return original(self, e, arm, record, build)

    live.Live.launch = launch

    def prewarm(self, e, arm, record, build):
        if e["id"] == "first" and (Path.home() / "interrupt-offline").exists():
            raise KeyboardInterrupt
        return offline(self, e, arm, record, build)

    live.Live.prewarm = prewarm
"""

BRIDGE = """#!/bin/sh
set -eu
test "$(git rev-parse --show-toplevel)" = "$PWD"
test -f fixture
for f in x86_64-windows/winmac_metal.dll x86_64-unix/winmac_metal.so \
    arm64-unix/winmac_metal.dylib gpu-family; do
    mkdir -p "$1/$(dirname "$f")"
    echo fixture > "$1/$f"
done
"""

BUILD = """#!/bin/sh
set -eu
[ -z "${_WINMAC_WIN_BUILT:-}" ] || return 0
test "$1" = "--version"
exe="target/x86_64-pc-windows-gnullvm/release/winmac.exe"
mkdir -p "$(dirname "$exe")"
echo fixture > "$exe"
"""

RUNNER = """
from pathlib import Path
from types import SimpleNamespace
import os, subprocess, sys, tomllib

def resolve_track_path(spec, tracks):
    return tracks / "downtown.toml" if spec == "downtown" else tracks / spec

def load_track(path, tracks):
    return [SimpleNamespace(env={{}}, **tomllib.loads(path.read_text()))]

def run_offline_prewarm(repro, repo, game, run_dir, cache_dir, base_env):
    sys.path.insert(0, {tests!r})
    from test_bench import fake_prewarm
    jobs = {{}}
    for phase in ("only", "recent"):
        data = subprocess.check_output(["bash", "fixture"], env=dict(base_env, WINMAC_PREWARM=phase), text=True)
        jobs[phase] = int(data)
    fake_prewarm(cache_dir, run_dir, jobs)
    if (Path.home() / "failed-offline").exists() and run_dir.parent.parent.name == "first":
        return False
    return True

if __name__ == "__main__":
    sys.path.insert(0, {tests!r})
    from test_bench import fake_runner
    args = sys.argv[1:]
    def opt(name):
        return args[args.index("--" + name) + 1]
    assert Path.cwd() == Path(opt("repo"))
    assert Path(opt("game")).is_file()
    assert Path(opt("tracks-dir")).is_dir()
    dest = Path(opt("out-dir"))
    mode = "cpu" if dest.parent.parent.name == "crash" and dest.name.startswith("B1") else "ok"
    if (Path.home() / "force-cold").exists() and dest.parent.parent.name == "second" and dest.name == "A1":
        mode = "cold"
    if (Path.home() / "gpu-reset").exists() and dest.name == "B2":
        mode = "reset"
    if (Path.home() / "fault-first-live").exists() and dest.parent.parent.name == "first" and dest.name.startswith("A-prep"):
        assert opt("prewarm") == "off"
        archive = Path(opt("cache-dir")) / "metal-cache-m4-v2-f1010-fixture/pipelines-g-00.metallib"
        assert archive.read_text() == "offline verified"
        archive.write_text("private failed warmup")
        mode = "reset"
    jobs = None
    if opt("prewarm") == "always":
        jobs = {{}}
        for phase in ("only", "recent", "0"):
            data = subprocess.check_output(["bash", "fixture"], env=dict(os.environ, WINMAC_PREWARM=phase), text=True)
            assert int(data) == 1
            if phase != "0":
                jobs[phase] = int(data)
    else:
        assert "BASH_ENV" not in os.environ
    sys.exit(fake_runner(args, {{}}, dest, mode, jobs))
"""


class Installed(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = base / "synthetic home"
        title = self.home / "title data/7952987A"
        title.mkdir(parents=True)
        (title / "settings.ini").write_text("[picture]\nframe_rate = 30\npresent_filter = linear\n")
        self.data = base / "application data"
        self.outside = base / "unrelated"
        self.outside.mkdir()
        self.other = base / "elsewhere"
        self.other.mkdir()
        controls = base / "controls"
        controls.mkdir()
        (controls / "sitecustomize.py").write_text(CONTROLS)
        tools = base / "fixture tools"
        tools.mkdir()
        brew = base / "toolchain"
        for name in ("mingw-w64/toolchain-x86_64", "llvm/bin", "lld/bin"):
            (brew / "opt" / name).mkdir(parents=True)
        (brew / "opt/llvm/bin/clang").touch()
        (brew / "opt/lld/bin/ld.lld").touch()
        for name, body in {
            "brew": f'printf "%s\\n" "{brew}"',
            "file": 'case "$2" in *converter*) echo "Mach-O arm64";; *) echo "Mach-O x86_64";; esac',
            "codesign": "exit 0",
            "sysctl": 'case "$2" in hw.memsize) echo 34359738368;; *) echo "Fixture Silicon";; esac',
            "cargo": 'test "$1" = --version && echo "cargo 1.98.1"',
            "rustc": 'test "$1" = --version && echo "rustc 1.98.1" || printf "%s\\n" "$HOME/rust-lib/$4"',
            "x86_64-w64-mingw32-gcc": "exit 99",
        }.items():
            self.program(tools / name, body)
        for target in ("x86_64-pc-windows-gnullvm", "x86_64-pc-windows-msvc"):
            lib = self.home / "rust-lib" / target
            lib.mkdir(parents=True)
            (lib / "libstd-fixture.rlib").touch()
        self.environment = {
            "HOME": str(self.home),
            "PATH": os.pathsep.join((str(tools), "/usr/bin", "/bin", "/usr/sbin", "/sbin")),
            "PYTHONPATH": str(controls),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

        runner = self.home / "public runner"
        self.repo(runner)
        (runner / "run-bench-mac.py").write_text(RUNNER.format(tests=str(TESTS)))
        shutil.copyfile(TESTS / "synthetic_scorer.py", runner / "score-bench-log.py")
        git(runner, "add", ".")
        git(runner, "commit", "-qm", "runner fixtures")
        virage = self.home / "fixture virage"
        (virage / "tracks").mkdir(parents=True)
        (virage / "tracks/downtown.toml").write_text('zone = "downtown"\nseconds = 60\n')
        (virage / "standard.dll").write_bytes(b"fixture standard mod")
        (virage / "preparation.dll").write_bytes(b"fixture preparation mod")

        wine = self.home / "bench Wine/bin"
        wine.mkdir(parents=True)
        for name in ("wine", "wineserver"):
            self.program(wine / name, "exit 99")
        (self.home / "bench prefix").mkdir()
        (self.home / "converter.dylib").touch()
        (self.home / "game").mkdir()
        (self.home / "game/test.exe").touch()
        self.machine_file = self.home / ".config/winmac-pr-bench/config.yaml"
        self.machine_file.parent.mkdir(parents=True)
        self.machine_file.write_text("""version: 1
paths:
  application_dir: ../../../application data
  runner_dir: ~/public runner
  virage_tracks: ~/fixture virage/tracks
  virage_mod: ~/fixture virage/standard.dll
  virage_preparation_mod: ~/fixture virage/preparation.dll
  wine: ~/bench Wine/bin/wine
  wine_prefix: ~/bench prefix
  metal_converter: ~/converter.dylib
  game_exe: ~/game/test.exe
  data_dir: ~/title data
""")

        self.source = base / "local source"
        self.repo(self.source)
        (self.source / "fixture").write_text('test -z "$BASH_ENV" || exit 1\necho "$WINMAC_PREWARM_JOBS"\n')
        scripts = self.source / "tools/macos"
        scripts.mkdir(parents=True)
        (scripts / "winmac.sh").write_text(BUILD)
        (scripts / "metal-bridge.sh").write_text(BRIDGE)
        for name in ("gnullvm-cc.sh", "repro-native.sh"):
            self.program(scripts / name, "exit 99")
        git(self.source, "add", "fixture", "tools/macos")
        git(self.source, "commit", "-qm", "seed")
        self.config = base / "configs/experiment.yaml"
        self.config.parent.mkdir()
        self.config.write_text("""version: 1
defaults:
  repository: ../local source
  threshold_percent: 3
  shader_jobs: 1
experiments:
  - id: synthetic
    baseline: {revision: main}
    candidate: {revision: main, env: {WINMAC_TEST: "1"}}
    notes: Synthetic data only
""")

    @staticmethod
    def program(path, body):
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o700)

    @staticmethod
    def repo(path):
        out("git", "init", "-q", "-b", "main", path)
        git(path, "config", "user.email", "test@example.invalid")
        git(path, "config", "user.name", "Fixture")

    def invoke(self, cwd, *args, expected=0, combined=False):
        p = subprocess.run(
            [CLI, *args],
            env=self.environment,
            cwd=cwd,
            text=True,
            capture_output=True,
            check=False,
            timeout=45,
        )
        self.assertEqual(p.returncode, expected, p.stderr + p.stdout[-1600:])
        return p.stdout if expected == 0 and not combined else p.stdout + p.stderr

    def test_installed_queue(self):
        self.invoke(self.outside, "plan", "../configs/experiment.yaml")
        (folder,) = (self.data / "queues").iterdir()
        plan = json.loads((folder / "plan.lock.json").read_text())
        packaged = [Path(p) for p in plan["tools"]["files"] if p.endswith("/prbench/cli.py")]
        self.assertIn("site-packages", str(packaged[0]))
        e = plan["experiments"][0]
        self.assertTrue(e["arms"]["A"]["reuse_windows_build"])
        for arm in e["arms"].values():
            self.assertEqual(arm["title_data"]["changes"]["frame_rate"]["saved"], "30")
            self.assertEqual(arm["title_data"]["source"], str(self.home / "title data/7952987A"))
        self.assertEqual(e["pipeline_quiet_seconds"], 5)
        self.assertIn(str(self.home / "fixture virage/preparation.dll"), plan["tools"]["files"])
        self.assertIn(str(self.home / "fixture virage/standard.dll"), plan["tools"]["files"])
        self.assertEqual(e["repository"], str(self.source))
        self.assertIn(str(folder), self.invoke(self.other, "status"))
        # All subsequent commands must survive loss of the source.
        self.source.rename(self.source.with_name("removed-source"))
        self.invoke(self.other, "run", self.config)
        self.assertIn("completed", self.invoke(self.outside, "status"))
        self.assertIn("Finished", self.invoke(self.outside, "--queue", folder.name, "status", "--watch"))
        self.invoke(self.other, "resume")
        self.invoke(self.outside, "report")
        self.assertEqual(
            self.invoke(self.other, "clean", "--dry-run").strip(), "Estimated total to remove: 0 B"
        )
        self.assertFalse((self.home / "Development").exists())
        self.assertFalse((self.home / "Library/Application Support/winmac-pr-bench" / DATABASE).exists())

        self.assertEqual(list(self.outside.iterdir()), [])
        self.assertEqual(list(self.other.iterdir()), [])
        db = sqlite3.connect(self.data / DATABASE)
        try:
            self.assertEqual(db.execute("SELECT count(*) FROM queues").fetchone()[0], 1)
        finally:
            db.close()
        self.assertIn("5.00", (folder / "summary.md").read_text())
        self.assertTrue((folder / "synthetic-results.md").is_file())
        result = json.loads((folder / "results.json").read_text())["jobs"]["synthetic"]
        (attempt,) = result["attempts"]
        for r in attempt["runs"]:
            env = r["score"]["meta"]["env_overrides"]
            self.assertEqual(env["_WINMAC_WIN_BUILT"], "1")
            self.assertEqual(env["WINMAC_FRAME_RATE"], "120")
            self.assertEqual(r["settings_checks"]["validation" if r["warm"] else "scored"]["caps"], ["120"])
            self.assertEqual("WINMAC_PACE_32" in env, r["warm"])
        self.assertEqual([r["label"] for r in attempt["runs"]][-4:], ["A1", "B1", "B2", "A2"])
        self.assertEqual(attempt["runs"][0]["prewarm_jobs"], {"only": 1, "recent": 1})
        for run in attempt["runs"]:
            self.assertTrue((Path(run["path"]) / "score.json").is_file())
        for a in e["arms"].values():
            tree, cache = (Path(a[k].format(attempt=1)) for k in ("tree", "cache"))
            self.assertTrue(tree.is_relative_to(self.data / "worktrees"))
            self.assertTrue(cache.is_relative_to(self.home / "Library/Caches/winmac-pr-bench"))
            self.assertFalse(tree.exists())
            self.assertFalse((tree.parent / "data").exists())
            self.assertIn("frame_rate = 30", (self.home / "title data/7952987A/settings.ini").read_text())
            self.assertFalse(cache.exists())
            self.assertTrue(Path(a["store"]).is_dir())
        source = self.outside / "warm cache"
        (source / "shaders/test/ab").mkdir(parents=True)
        file = source / "shaders/test/ab/entry"
        file.write_text("fixture")
        seed = json.loads(
            self.invoke(
                self.other,
                "seed",
                "create",
                "manual",
                "--experiment",
                "synthetic",
                "--source",
                source,
                "--arm",
                "A",
                "--allow-copy-fallback",
            )
        )
        key = seed["id"]
        listing = self.invoke(self.outside, "seed", "list")
        self.assertIn(key, listing)
        self.assertIn("7 B logical", listing)
        info = json.loads(self.invoke(self.other, "seed", "inspect", key))
        self.assertEqual(info["revision"], e["arms"]["A"]["revision"])
        self.assertEqual(info["inventory"]["logical_bytes"], 7)
        preview = self.invoke(self.other, "seed", "remove", key, "--dry-run")
        self.assertIn("Would remove", preview)
        self.assertIn("7 B logical", preview)
        self.assertIn("7 B logical", self.invoke(self.other, "seed", "remove", key))
        self.assertNotIn(key, self.invoke(self.other, "seed", "list"))
        self.assertEqual(file.read_text(), "fixture")
        print("Synthetic queue", folder)

    def test_installed_profile_approval(self):
        preset = self.source / "tools/macos/sets/fixture.txt"
        preset.parent.mkdir()
        preset.write_text("WINMAC_METAL_MTL4_COMPILER=1\n")
        git(self.source, "add", str(preset))
        git(self.source, "commit", "-qm", "Add synthetic preset")
        self.machine_file.write_text(
            self.machine_file.read_text()
            + """
defaults:
  profile: fixture
  threshold_percent: 3
  shader_jobs: 1
profiles:
  fixture:
    extends: series-x
    env: {WINMAC_SET: fixture}
    preset_sha256: "0000000000000000000000000000000000000000000000000000000000000000"
"""
        )
        self.invoke(self.other, "validate", self.config)
        self.assertIn("preset SHA-256", self.invoke(self.outside, "doctor", self.config, combined=True))
        self.invoke(self.outside, "plan", self.config)
        (folder,) = (self.data / "queues").iterdir()
        lock = folder / "plan.lock.json"
        contents = lock.read_bytes()
        self.assertIn("preset SHA-256", contents.decode())
        self.assertIn("approval required", self.invoke(self.other, "run", self.config, expected=2))
        self.assertIn(
            "unknown experiment", self.invoke(self.other, "retry", "typo", "--accept-deviations", expected=2)
        )
        self.assertFalse((folder / "configuration-accepted").exists())
        self.invoke(self.other, "run", self.config, "--accept-deviations")
        self.assertTrue((folder / "configuration-accepted").is_file())
        self.assertEqual(lock.read_bytes(), contents)
        output = json.loads((folder / "results.json").read_text())
        self.assertTrue(output["configuration_approval"]["accepted"])
        observed = output["jobs"]["synthetic"]["attempts"][0]["runs"][0]["workload_evidence"]
        self.assertEqual(observed["validation"]["archive_compiler"], "metal4")
        self.invoke(self.other, "resume")

    def test_offline_checks_use_imported_remote_refs(self):
        preset = self.source / "tools/macos/sets/fixture.txt"
        preset.parent.mkdir()
        preset.write_text("WINMAC_METAL_MTL4_COMPILER=1\n")
        pin = self.source / "rust-toolchain.toml"
        pin.write_text('[toolchain]\nchannel = "1.98.1"\n')
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "Add remote preset and Rust pin")
        self.config.write_text(
            self.config.read_text()
            .replace(
                "repository: ../local source",
                "repository: fixture/WinMac\n  env: {WINMAC_SET: fixture}",
            )
            .replace("candidate: {revision: main", "candidate: {revision: refs/heads/main")
        )
        self.environment.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0=f"url.{self.source}.insteadOf",
            GIT_CONFIG_VALUE_0="https://github.com/fixture/WinMac.git",
        )
        self.assertIn("import with plan", self.invoke(self.other, "validate", self.config, expected=2))
        self.invoke(self.outside, "plan", self.config)
        (cache,) = (self.data / "repositories").glob("*.git")
        revision = git(cache, "rev-parse", "--verify", "refs/source/heads/main")
        self.assertEqual(revision, git(self.source, "rev-parse", "HEAD"))
        self.environment["GIT_ALLOW_PROTOCOL"] = ""
        self.invoke(self.other, "validate", self.config)
        self.assertIn(
            "Rust target x86_64-pc-windows-gnullvm installed", self.invoke(self.other, "doctor", self.config)
        )

    def test_clean_saved_seeds(self):
        self.invoke(self.other, "plan", self.config)
        (selected,) = (self.data / "queues").iterdir()
        source = self.outside / "warm cache"
        (source / "shaders/test/ab").mkdir(parents=True)
        (source / "shaders/test/ab/entry").write_text("fixture")
        seed_ids = {}
        for name in ("pinned", "unused"):
            seed = self.invoke(
                self.other,
                "seed",
                "create",
                name,
                "--experiment",
                "synthetic",
                "--arm",
                "A",
                "--source",
                source,
                "--allow-copy-fallback",
            )
            seed_ids[name] = json.loads(seed)["id"]
        pinned, unused = (seed_ids[name] for name in ("pinned", "unused"))
        self.config.write_text(
            self.config.read_text().replace(
                "defaults:\n", f"defaults:\n  cache: {{mode: seeded, seed: {pinned}}}\n"
            )
        )
        self.invoke(self.other, "plan", self.config)
        (dependent,) = set((self.data / "queues").iterdir()) - {selected}
        locked = (dependent / "plan.lock.json").read_bytes()
        path = self.data / "cache-seeds"
        sizes = {key: int(out("du", "-sk", path / key).split()[0]) * 1024 for key in seed_ids.values()}

        def clean(*options, expected=0):
            return self.invoke(self.outside, "--queue", selected.name, "clean", *options, expected=expected)

        self.assertIn("--force requires --seeds", clean("-f", expected=2))
        self.assertEqual(clean("--dry-run").strip(), "Estimated total to remove: 0 B")
        preview = clean("--seeds", "--dry-run").strip().splitlines()
        self.assertEqual(preview, [f"Estimated total to remove: {format_size(sizes[unused])}"])
        verbose = clean("--seeds", "--dry-run", "--verbose")
        self.assertIn(f"Would remove · seed {unused}", verbose)
        self.assertIn(
            f"Keep · seed {pinned} (pinned) · referenced by resumable queues {dependent.name}", verbose
        )
        forced = clean("--seeds", "--force", "--dry-run", "--verbose")
        self.assertIn(f"Would remove · seed {pinned}", forced)
        self.assertIn(f"Estimated total to remove: {format_size(sum(sizes.values()))}", forced)
        self.assertTrue((path / unused).is_dir())
        self.assertTrue((path / pinned).is_dir())

        clean("--seeds")
        self.assertFalse((path / unused).exists())
        self.assertTrue((path / pinned).is_dir())
        clean("--seeds", "-f")
        self.assertFalse((path / pinned).exists())
        self.assertEqual(self.invoke(self.other, "seed", "list").strip(), "")
        self.assertEqual((dependent / "plan.lock.json").read_bytes(), locked)

    def test_remove_queue_results(self):
        folders = []
        for _ in range(3):
            self.invoke(self.other, "plan", self.config)
            (folder,) = set((self.data / "queues").iterdir()) - set(folders)
            folders.append(folder)
            if len(folders) < 3:
                self.invoke(self.other, "resume")
            else:
                self.invoke(self.other, "report")
        first, second, pending = folders
        (pending / "raw").mkdir(exist_ok=True)
        (pending / "raw" / "fixture.log").write_text("pending evidence")
        locked = {folder: (folder / "plan.lock.json").read_bytes() for folder in folders}
        names = ("summary.md", "results.json", "synthetic-results.md", "raw")

        def size(folder):
            return sum(int(out("du", "-sk", folder / name).split()[0]) * 1024 for name in names)

        def preview_total(count):
            return f"Estimated total to remove: {format_size(count)}"

        individual = ("results", "remove", first.name)
        self.assertEqual(
            self.invoke(self.outside, *individual, "--dry-run").strip(), preview_total(size(first))
        )
        eligible_total = size(first) + size(second)
        bulk = ("clean", "--results")
        self.assertEqual(self.invoke(self.outside, *bulk, "--dry-run").strip(), preview_total(eligible_total))
        verbose = self.invoke(self.outside, *bulk, "--dry-run", "--verbose")
        self.assertIn(f"Keep · queue {pending.name}", verbose)
        self.assertIn(f"Would remove · queue {second.name}", verbose)
        self.assertEqual(
            self.invoke(self.outside, *bulk, "-f", "--dry-run").strip(),
            preview_total(eligible_total + size(pending)),
        )
        self.assertIn(
            "still has jobs that can resume or retry",
            self.invoke(self.outside, "results", "remove", pending.name, expected=2),
        )
        self.assertTrue(all((folder / name).exists() for folder in folders for name in names))

        # A linked result must never remove or change the linked file.
        outside_report = self.outside / "unrelated-report.md"
        outside_report.write_text("keep this file")
        report = first / "summary.md"
        report.rename(first / "saved-summary.md")
        report.symlink_to(outside_report)
        self.assertIn("unsafe queue results path", self.invoke(self.outside, *individual, "-f", expected=2))
        self.assertEqual(outside_report.read_text(), "keep this file")
        self.assertTrue((first / "raw").exists())
        report.unlink()
        (first / "saved-summary.md").rename(report)

        self.invoke(self.outside, *individual)
        self.assertFalse(any((first / name).exists() for name in names))
        self.assertTrue(all((second / name).exists() for name in names))
        self.invoke(self.outside, *bulk)
        self.assertFalse(any((second / name).exists() for name in names))
        self.assertTrue(all((pending / name).exists() for name in names))
        self.invoke(self.outside, *bulk, "-f")
        self.assertFalse(any((folder / name).exists() for folder in folders for name in names))
        for folder in folders:
            self.assertEqual((folder / "plan.lock.json").read_bytes(), locked[folder])
        self.assertIn("completed", self.invoke(self.outside, "--queue", first.name, "status"))
        self.assertIn("pending", self.invoke(self.outside, "--queue", pending.name, "status"))

    def shared_config(self, overrides=""):
        baseline = git(self.source, "rev-parse", "HEAD")
        worktree = self.other / "preparation"
        git(self.source, "worktree", "add", "--detach", "-q", str(worktree), baseline)
        rows = []
        for name in ("first", "second", "third"):
            (worktree / name).write_text(name)
            git(worktree, "add", name)
            git(worktree, "commit", "-qm", name)
            candidate = git(worktree, "rev-parse", "HEAD")
            rows.append(
                f"  - id: {name}\n    baseline: {{revision: {baseline}}}\n"
                f"    candidate: {{revision: {candidate}}}\n"
            )
            git(worktree, "checkout", "-q", "--detach", baseline)
        rows[1] += overrides
        self.config.write_text(
            "version: 1\ndefaults:\n  repository: ../local source\n  threshold_percent: 3\n  shader_jobs: 1\nexperiments:\n"
            + "".join(rows)
        )
        (self.home / "exercise-shared").touch()
        self.invoke(self.other, "plan", self.config)
        (folder,) = (self.data / "queues").iterdir()
        plan = json.loads((folder / "plan.lock.json").read_text())
        git(self.source, "worktree", "remove", str(worktree))
        shutil.rmtree(self.source)
        for arm in plan["experiments"][0]["arms"].values():
            store = Path(arm["store"])
            git(store, "gc", "--prune=now")
            self.assertEqual(
                git(store, "show-ref", "--verify", "--hash", "refs/pins/" + arm["revision"]), arm["revision"]
            )
        return folder, plan

    def test_shared_queue(self):
        folder, plan = self.shared_config()
        lock = (folder / "plan.lock.json").read_bytes()
        (self.home / "interrupt-once").touch()
        self.invoke(self.other, "resume", expected=130)
        jobs = json.loads((folder / "results.json").read_text())["jobs"]
        self.assertEqual([job["state"] for job in jobs.values()], ["completed", "interrupted", "pending"])
        preview = self.invoke(self.other, "clean", "--dry-run", "--verbose")
        self.assertNotIn("shared baseline", preview)
        self.assertNotIn("shared build", preview)
        self.assertTrue((folder / "raw/first/1/A1/score.json").is_file())
        self.assertFalse(Path(plan["experiments"][0]["arms"]["A"]["tree"].format(attempt=1)).exists())
        producer = jobs["first"]["attempts"][0]
        (ref,) = producer["shared_baseline"].values()
        cache = Path(plan["experiments"][1]["arms"]["A"]["cache"].format(attempt=1))
        snapshot = cache.parents[2] / "shared" / "baseline" / ref["id"] / "marker"
        self.assertFalse(os.path.samestat(snapshot.stat(), (cache / ".bench-warm.json").stat()))
        self.invoke(self.other, "resume")
        self.assertEqual((folder / "plan.lock.json").read_bytes(), lock)
        jobs = json.loads((folder / "results.json").read_text())["jobs"]
        attempts = [a for job in jobs.values() for a in job["attempts"]]
        for job in jobs.values():
            self.assertEqual(job["state"], "completed")
            scored = [r for r in job["attempts"][-1]["runs"] if not r["warm"]]
            self.assertEqual([r["label"] for r in scored], ["A1", "B1", "B2", "A2"])
            self.assertTrue(all(r["valid"] for r in scored))
        self.assertEqual(len(list((folder / "raw").rglob("*-build.log"))), 4)
        warm = [r for a in attempts for r in a["runs"] if r["warm"] and r.get("valid")]
        self.assertEqual(len(warm), 4)
        self.assertEqual(sum(r["label"].startswith("A") for r in warm), 1)
        caches = [
            info
            for a in attempts
            for info in a.get("cache_reuse", {}).values()
            if info["status"] in ("cloned", "copied")
        ]
        snapshots = [a["baseline_snapshot"] for a in attempts if "baseline_snapshot" in a]
        self.assertEqual(len(caches), 5)
        self.assertEqual(len(snapshots), 1)
        transfers = caches + snapshots
        self.assertTrue(all(t["cloned"] + t["copied"] > 0 for t in transfers))
        self.assertEqual(jobs["third"]["attempts"][0]["cache_reuse"]["A"]["source"], "first")
        preview = self.invoke(self.other, "clean", "--dry-run").strip()
        verbose = self.invoke(self.other, "clean", "--dry-run", "--verbose").splitlines()
        self.assertIn("shared baseline", "\n".join(verbose))
        shared_paths = [Path(line.split(" · ")[-1]) for line in verbose if " · shared " in line]
        shared_bytes = sum(int(out("du", "-sk", path).split()[0]) * 1024 for path in shared_paths)
        self.assertGreater(shared_bytes, 0)
        self.assertEqual(preview, f"Estimated total to remove: {format_size(shared_bytes)}")
        self.assertEqual(verbose[-1], preview)
        self.invoke(self.other, "clean")
        self.assertTrue((folder / "raw/first/1/A1/score.json").is_file())
        print(
            "Shared mock queue: 4 builds, 4 successful preparations, 12 measurements, "
            f"{len(transfers)} cache transfers ({sum(t['cloned'] for t in transfers)} APFS file clones, "
            f"{sum(t['copied'] for t in transfers)} file copies)"
        )

    def test_shared_queue_incompatible_inputs(self):
        folder, _ = self.shared_config('    env: {WINMAC_CONSERVATIVE_GRID: "1"}\n')
        self.invoke(self.other, "resume")
        jobs = json.loads((folder / "results.json").read_text())["jobs"]
        second = jobs["second"]["attempts"][0]
        self.assertEqual(second["build_reuse"]["A"]["status"], "reused")
        self.assertEqual(second["runs"][0]["label"], "A-prep1")
        self.assertEqual(jobs["third"]["attempts"][0]["build_reuse"]["A"]["status"], "reused")
        self.assertEqual(len(list((folder / "raw").rglob("A-build.log"))), 1)
        self.assertEqual(len(list((folder / "raw" / "second").rglob("A-prep*.offline.log"))), 1)

    def test_shared_queue_incompatible_build_inputs(self):
        folder, _ = self.shared_config('    env: {WINMAC_DXC_JOBS: "2"}\n')
        self.invoke(self.other, "resume")
        jobs = json.loads((folder / "results.json").read_text())["jobs"]
        second = jobs["second"]["attempts"][0]
        self.assertEqual(second["build_reuse"]["A"]["status"], "build")
        self.assertTrue(list((folder / "raw" / "second").rglob("A-prep*.offline.log")))

    def test_shared_offline_is_reused_then_upgraded_to_live_ready(self):
        folder, plan = self.shared_config()
        (self.home / "fault-first-live").touch()
        (self.home / "interrupt-once").touch()
        self.invoke(self.other, "resume", expected=130)
        jobs = json.loads((folder / "results.json").read_text())["jobs"]
        self.assertEqual([job["state"] for job in jobs.values()], ["failed", "interrupted", "pending"])
        source = jobs["first"]["attempts"][0]
        (offline,) = source["shared_offline"].values()
        self.assertNotIn("shared_baseline", source)
        cache = Path(plan["experiments"][0]["arms"]["A"]["cache"].format(attempt=1))
        retained = cache.parents[2] / "shared" / "offline" / offline["id"] / "data"
        archive = retained / "metal-cache-m4-v2-f1010-fixture/pipelines-g-00.metallib"
        self.assertEqual(archive.read_text(), "offline verified")
        self.assertFalse((retained / ".bench-warm.json").exists())
        preview = self.invoke(self.other, "clean", "--dry-run")
        self.assertNotIn("shared offline", preview)
        self.assertNotIn("shared build", preview)
        before = list((folder / "raw").rglob("A-prep*.offline.log"))
        self.assertEqual(len(before), 1)
        self.invoke(self.other, "resume", expected=1)
        jobs = json.loads((folder / "results.json").read_text())["jobs"]
        self.assertEqual([job["state"] for job in jobs.values()], ["failed", "completed", "completed"])
        self.assertEqual(list((folder / "raw").rglob("A-prep*.offline.log")), before)
        self.assertEqual(len(list((folder / "raw").rglob("A-build.log"))), 1)
        second = jobs["second"]["attempts"][0]
        self.assertEqual(second["cache_reuse"]["A"]["preparation"], "offline")
        self.assertTrue(second["runs"][0]["valid"])
        self.assertIn("shared_baseline", second)
        self.assertEqual(jobs["third"]["attempts"][0]["cache_reuse"]["A"]["source"], "second")
        self.assertFalse(
            any(run["warm"] and run["label"].startswith("A") for run in jobs["third"]["attempts"][0]["runs"])
        )
        self.assertEqual(archive.read_text(), "offline verified")

    def test_failed_offline_cannot_publish_baseline_snapshot(self):
        folder, _ = self.shared_config()
        (self.home / "failed-offline").touch()
        self.invoke(self.other, "resume", expected=1)
        jobs = json.loads((folder / "results.json").read_text())["jobs"]
        self.assertEqual(jobs["first"]["state"], "failed")
        first = jobs["first"]["attempts"][0]
        self.assertNotIn("shared_offline", first)
        self.assertNotIn("shared_baseline", first)
        self.assertTrue(list((folder / "raw" / "second").rglob("A-prep*.offline.log")))

    def test_interrupted_offline_cannot_publish_baseline_snapshot(self):
        folder, _ = self.shared_config()
        (self.home / "interrupt-offline").touch()
        self.invoke(self.other, "resume", expected=130)
        jobs = json.loads((folder / "results.json").read_text())["jobs"]
        self.assertEqual(jobs["first"]["state"], "interrupted")
        self.assertNotIn("shared_offline", jobs["first"]["attempts"][0])

    def test_shared_queue_cold_clone(self):
        folder, _ = self.shared_config()
        (self.home / "interrupt-once").touch()
        self.invoke(self.other, "resume", expected=130)
        (self.home / "force-cold").touch()
        self.invoke(self.other, "resume")
        jobs = json.loads((folder / "results.json").read_text())["jobs"]
        attempt = jobs["second"]["attempts"][-1]
        self.assertEqual(attempt["retries"], {"cold-A": 1})
        self.assertEqual(attempt["cache_reuse"]["A"]["fallback"], "shared baseline cold; full preparation")
        warmed_a = next(r for r in attempt["runs"] if r["label"] == "A-prep1")
        self.assertFalse(warmed_a.get("reuse_offline", False))
        self.assertEqual(
            [r["label"] for r in attempt["runs"] if not r["warm"] and r["valid"]],
            ["A1", "B1", "B2", "A2"],
        )

    def test_doctor_checks_pinned_rust_from_an_unrelated_directory(self):
        pin = self.source / "rust-toolchain.toml"
        pin.write_text('[toolchain]\nchannel = "1.98.1"\ntargets = ["x86_64-pc-windows-msvc"]\n')
        git(self.source, "add", pin.name)
        git(self.source, "commit", "-qm", "pin Rust for doctor")
        output = self.invoke(self.other, "doctor", self.config)
        self.assertIn("rustc 1.98.1", output)
        self.assertIn("Rust target x86_64-pc-windows-msvc installed", output)
        (self.home / "rust-lib/x86_64-pc-windows-gnullvm/libstd-fixture.rlib").unlink()
        output = self.invoke(self.other, "doctor", self.config, expected=2)
        self.assertIn("effective Rust toolchain lacks x86_64-pc-windows-gnullvm", output)
        self.assertFalse(self.data.exists())

    def test_machine_config(self):
        file = self.machine_file
        explicit = file.read_text()
        source = self.home / "title data/0123ABCD"
        (self.home / "title data/7952987A").rename(source)
        explicit = (
            explicit.replace("version: 1", 'version: 1\ntitle_id: "0123abcd"')
            + "  cache_dir: ~/local caches\n"
        )
        file.write_text(explicit.replace("~/fixture virage/preparation.dll", "~/missing preparation.dll"))
        self.assertIn("missing prerequisites", self.invoke(self.other, "doctor", expected=2))
        file.write_text(explicit)
        self.assertIn(str(source), self.invoke(self.other, "doctor"))
        self.assertFalse(self.data.exists())
        self.invoke(self.outside, "plan", self.config)
        (folder,) = (self.data / "queues").iterdir()
        plan = json.loads((folder / "plan.lock.json").read_text())
        self.assertEqual(plan["machine"]["title_id"], source.name)
        for a in plan["experiments"][0]["arms"].values():
            self.assertEqual(a["title_data"]["source"], str(source))
            self.assertTrue(Path(a["cache"]).is_relative_to(self.home / "local caches"))
        file.write_text(explicit.replace("~/local caches", "~/changed"))
        self.assertIn("machine settings changed", self.invoke(self.other, "resume", expected=2))
        self.invoke(self.other, "clean", "--dry-run", expected=2)
        self.assertIn(str(folder), self.invoke(self.other, "status"))
        self.assertFalse((self.home / "changed").exists())
        file.write_text(explicit)
        self.invoke(self.other, "resume")
        self.assertIn("completed", self.invoke(self.outside, "status"))
        self.assertIn("frame_rate = 30", (source / "settings.ini").read_text())

    def test_changed_mod_stops_before_measurement(self):
        self.invoke(self.outside, "plan", self.config)
        mod = self.home / "fixture virage/preparation.dll"
        mod.write_bytes(b"changed fixture mod")
        output = self.invoke(self.other, "resume", expected=2)
        self.assertIn("locked tooling changed", output)
        (folder,) = (self.data / "queues").iterdir()
        self.assertFalse(list(folder.rglob("A1")))

    def test_gpu_recovery_and_cleanup(self):
        (self.home / "gpu-reset").touch()
        self.invoke(self.outside, "plan", self.config)
        (folder,) = (self.data / "queues").iterdir()
        self.invoke(self.other, "resume")
        result = json.loads((folder / "results.json").read_text())["jobs"]["synthetic"]
        (event,) = result["gpu_events"]
        self.assertEqual(event["status"], "recovered")
        self.assertEqual(event["validation"][0]["status"], "passed")
        self.assertIn("readback passed", (folder / "summary.md").read_text())
        self.assertTrue((folder / "raw/synthetic/1/B2/winmac.log").is_file())
        for label in ("A1", "B1", "B2", "A2"):
            self.assertTrue((folder / f"raw/synthetic/1/{label}-retry1/score.json").is_file())
        self.invoke(self.other, "clean")
        self.assertTrue((folder / "raw/synthetic/1/B2/winmac.log").is_file())

    def test_failed_then_successful(self):
        config = self.config.read_text().replace(
            "  - id: synthetic",
            "  - id: crash\n    baseline: {revision: main}\n    candidate: {revision: main}\n  - id: synthetic",
        )
        self.config.write_text(config)
        self.invoke(self.outside, "run", self.config, expected=1)
        (folder,) = (self.data / "queues").iterdir()
        jobs = json.loads((folder / "results.json").read_text())["jobs"]
        self.assertEqual([j["state"] for j in jobs.values()], ["failed", "completed"])
        a = jobs["crash"]["attempts"][0]
        self.assertEqual(a["retries"], {"cpu": 1})
        self.assertEqual(len(a["failures"]), 2)
        self.assertIn("exhausted", a["error"])
        self.assertTrue((Path(a["raw"]) / "B1-retry1/winmac.log").exists())
        self.assertNotIn("comparison", a)
        self.assertEqual(a["failures"][0]["health"], "passed")
        self.assertEqual(a["failures"][0]["exit"], 1)
        self.assertTrue((Path(a["raw"]) / "B1/winmac.log").exists())
        self.assertIn("CPU exception", self.invoke(self.other, "status"))
        self.assertIn("CPU exception", (folder / "summary.md").read_text())
        self.assertIn("continue", (folder / "crash-results.md").read_text())
        self.assertEqual(
            [r["label"] for r in jobs["synthetic"]["attempts"][0]["runs"]][-4:], ["A1", "B1", "B2", "A2"]
        )
        print("Mixed synthetic queue", folder)
