"""Freeze local lab inputs and all revisions before allocating any live work."""

import copy
import hashlib
import os
import platform
import runpy
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

from . import paths as local
from . import seeds, title_data
from .config import deviation, profile_inputs, require, resolve_workload
from .failures import Halt, diagnostic, transient
from .paths import arm_paths
from .revisions import Resolver, git, out

PREWARM_HOOK = Path(__file__).with_name("prewarm.bash")
WINMAC_HELPERS = Path(__file__).parent / "helpers/winmac"
COMPILE = WINMAC_HELPERS / "compile.bash"
BENCH = {
    "WINMAC_PREWARM_JOBS": "1",
    "WINMAC_LOG": "info",
    "WINMAC_METAL_MEMLOG": "1",
    "WINMAC_METAL_STATS": "1",
    "WINMAC_DIAGNOSTICS": "0",
    "WINMAC_METAL_HITCH_MS": "0",
    "WINMAC_METAL_FPS_OVERLAY": "0",
}


def clean_env():
    return {k: os.environ[k] for k in ("HOME", "TMPDIR", "LANG") if k in os.environ} | {
        "PATH": local.search_path(),
        "MTL_HUD_ENABLED": "0",
    }


def prerequisites(rows=()):
    """Inspect installed paths without running Wine or the benchmark."""
    m = local.machine
    require(
        platform.system() == "Darwin" and platform.machine() == "arm64",
        "planning and execution require a native arm64 Python on Apple Silicon macOS",
    )
    for name in (
        "runner_dir",
        "virage_tracks",
        "virage_mod",
        "virage_preparation_mod",
        "game_exe",
        "data_dir",
        "wine",
        "wine_prefix",
        "metal_converter",
    ):
        require(getattr(m, name), f"set paths.{name} in the machine configuration")
    folders = (m.virage_tracks, m.data_dir / m.title_id, m.wine_prefix)
    files = (m.runner, m.scorer, m.game_exe, m.metal_converter, m.virage_mod, m.virage_preparation_mod)
    programs = (m.wine, m.wine.parent / "wineserver")
    missing = [str(p) for p in folders if not p.is_dir() or not os.access(p, os.R_OK | os.X_OK)]
    missing.extend(str(p) for p in files if not p.is_file() or not os.access(p, os.R_OK))
    missing.extend(str(p) for p in programs if not p.is_file() or not os.access(p, os.X_OK))
    commands = {
        "codesign",
        "git",
        "bash",
        "sh",
        "file",
        "caffeinate",
        "pmset",
        "sysctl",
        "ps",
        "du",
        "ioreg",
        "brew",
        "cargo",
        "rustc",
        "xcrun",
    }
    if not rows or any(e["arms"]["A"]["runtime"] == "rosetta" for e in rows):
        commands.add("x86_64-w64-mingw32-gcc")
    if any(e["arms"]["A"]["runtime"] != "rosetta" for e in rows):
        commands.add("arm64ec-w64-mingw32-clang")
    missing.extend(
        f"{tool} (on PATH)" for tool in sorted(commands) if not shutil.which(tool, path=local.search_path())
    )
    require(not missing, "install or configure missing prerequisites:\n" + "\n".join(missing))
    arm64 = "arm64" in out("file", "-bL", m.wine)
    if rows:
        require(
            all((e["arms"]["A"]["runtime"] != "rosetta") == arm64 for e in rows),
            "configured Wine architecture does not match the experiment runtime",
        )
    verify_wine(m.wine, native=arm64)
    require(
        "arm64" in out("file", "-bL", m.metal_converter),
        "paths.metal_converter must provide the arm64 slice required by offline prewarm",
    )
    for mod in (m.virage_mod, m.virage_preparation_mod):
        require(mod.stat().st_size > 0, f"empty VIrage DLL at {mod}")
    return toolchain()


def verify_wine(wine, *, native):
    # The Rosetta launcher attempts an ad-hoc signature when verification fails.
    # Refuse that condition before starting a build or running a flight.
    runtime = wine.parent / "../lib/wine"
    if native:
        candidates = [runtime / "aarch64-unix/wine.app"]
    else:
        loader = runtime / "x86_64-unix/wine"
        candidates = [wine, *(p for p in (loader, loader.with_name("wine-preloader")) if p.is_file())]
    for path in candidates:
        try:
            out("codesign", "--verify", path, stderr=subprocess.PIPE, timeout=15)
        except subprocess.CalledProcessError as exc:
            raise ValueError(
                f"provision a correctly signed benchmark Wine runtime; signature check failed for {path}"
            ) from exc


def toolchain():
    # Older WinMac linkers have Homebrew layout defaults. Pass the actual
    # prefixes so their builds do not depend on that installation location.
    brew = Path(out("brew", "--prefix", env=clean_env()))
    roots = {
        "MINGW_PREFIX": brew / "opt/mingw-w64/toolchain-x86_64",
        "LLVM_PREFIX": brew / "opt/llvm",
        "LLD_PREFIX": brew / "opt/lld",
    }
    for path in (
        roots["MINGW_PREFIX"],
        roots["LLVM_PREFIX"] / "bin/clang",
        roots["LLD_PREFIX"] / "bin/ld.lld",
    ):
        require(path.exists(), f"missing build dependency {path}; install Homebrew mingw-w64, llvm and lld")
    return {k: str(v) for k, v in roots.items()}


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def fingerprint(rows):
    m = local.machine
    package = Path(__file__).parent
    inputs = (
        m.runner,
        m.scorer,
        m.wine,
        m.wine.parent / "wineserver",
        m.metal_converter.resolve(),
        *package.glob("*.py"),
        *package.glob("*.bash"),
        m.virage_mod,
        m.virage_preparation_mod,
        *(p for p in WINMAC_HELPERS.iterdir() if p.is_file()),
        *m.virage_tracks.rglob("*.toml"),
    )
    files = {str(p): digest(p) for p in inputs}
    settings = m.data_dir / m.title_id / "settings.ini"
    files[str(settings)] = digest(settings) if settings.exists() else None
    for e in rows:
        if "skip" in e:
            continue
        path = Path(e["route"])
        files[str(path)] = digest(path)
        for arm in e["arms"].values():
            if arm.get("compiler_input"):
                p = Path(arm["compiler_input"])
                files[str(p)] = digest(p)
    game = m.game_exe.resolve(strict=True)
    stat = game.stat()
    return {
        "files": files,
        "game": [str(game), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns],
        "runner": git(m.runner_dir, "rev-parse", "HEAD"),
        "macOS": platform.mac_ver()[0],
        "chip": out("sysctl", "-n", "machdep.cpu.brand_string"),
        "logical_cpus": os.cpu_count() or 1,
        "ram": int(out("sysctl", "-n", "hw.memsize")),
        "python": sys.version,
        "path": local.search_path(),
    }


def check_tooling(q, *, accept_cli_update=False):
    current = fingerprint(q.spec["experiments"])
    update = max(
        (job["recovery_tools"] for job in q.jobs.values() if "recovery_tools" in job),
        key=lambda record: record["at"],
        default=None,
    )
    authorized = q.spec["tools"] if update is None else update["tools"]
    if current == authorized:
        return current
    if accept_cli_update:
        package = Path(__file__).parent
        cli_files = {str(path) for pattern in ("*.py", "*.bash") for path in package.glob(pattern)}
        locked = q.spec["tools"]
        if current.keys() == locked.keys() and current["files"].keys() == locked["files"].keys():
            unchanged = {key: value for key, value in current.items() if key != "files"}
            if unchanged == {key: value for key, value in locked.items() if key != "files"} and all(
                value == locked["files"][path]
                for path, value in current["files"].items()
                if path not in cli_files
            ):
                return current
    require(False, "locked tooling changed")


def effective(a, tree, cache, build_tools):
    m = local.machine
    native = a["runtime"] != "rosetta"
    if native:
        require(int(platform.mac_ver()[0].split(".")[0] or 0) >= 27, "native runtime requires macOS 27+")
    data = tree.parent / "data"
    fsr = a.get("workload", a["inputs"]).get("WINMAC_FSR4", "0") != "0"
    bridge = ("metal-arm64" if native else "metal") + ("-fsr4" if fsr else "")
    env = (
        a["inputs"]
        | BENCH
        | build_tools
        | {
            "WINE": str(m.wine),
            "WINEPREFIX": str(m.wine_prefix),
            "WINMAC_MSC_LIB": str(m.metal_converter.resolve(strict=True)),
            "WINMAC_GAME_DIR": title_data.windows(m.game_exe.resolve().parent),
            "WINMAC_GPU": "metal",
            "WINMAC_CACHE_DIR": str(cache),
            "WINMAC_METAL_CACHE": str(cache),
            "WINMAC_DATA_DIR": title_data.windows(data),
            "WINMAC_CONFIG": title_data.windows(data / "winmac.toml"),
            "CARGO_TARGET_DIR": str(tree / "target"),
            "BRIDGE_DIR": bridge,
            "WINMAC_BRIDGE_ARCH": "arm64" if native else "x86_64",
            "WINMAC_ARM64EC": "0",
        }
    )
    # Older WinMac launchers consult another installation under HOME when
    # Wine's own DXC is missing. Limit discovery to the selected Wine and PATH.
    library = m.wine.parent / "../lib/external/D3DMetal.framework/Versions/A/Resources/libdxcompiler.dylib"
    env["DXC_LIB"] = str(library.resolve() if library.is_file() else Path(os.devnull))
    if native:
        env.update(WINMAC_WINE_ARM64="1", WINMAC_ARM64_TRANSLATOR=a["runtime"][6:])
    if dxc := shutil.which("dxc", path=local.search_path()):
        env["WINMAC_HELPER_DXC"] = dxc
    if fsr:
        require(
            m.fsr4_root and m.fsr4_root.is_dir(),
            "set paths.fsr4_root to a provisioned upstream FSR 4 runtime",
        )
        env["WINMAC_FSR4_ROOT"] = str(m.fsr4_root)
    return env


def resolve(e, root, resolvers):
    for key, arm in e["arms"].items():
        e["planning_arm"] = key
        repo = arm.setdefault("source_repo", e["repository"])
        if repo not in resolvers:
            resolvers[repo] = Resolver(root, repo)
        arm["store"] = str(resolvers[repo].store)
        arm["revision"] = resolvers[repo].pin(repo, arm["revision"])
    e.pop("planning_arm")


def inspect_presets(e, sources):
    """Compare the actual revision-local preset bytes without running a launcher."""
    changes = []
    operator = e.get("configuration", {}).get("operator_profile")
    for side, a in e["arms"].items():
        inputs = a["inputs"]
        name = inputs.get("WINMAC_SET")
        if not name:
            continue
        repo, revision = sources[side]
        path = f"tools/macos/sets/{name}.txt"
        entry = git(repo, "ls-tree", revision, "--", path)
        require(
            entry.startswith(("100644 blob ", "100755 blob ")),
            f"{e['id']}/{side} missing regular preset {path}",
        )
        contents = git(repo, "show", f"{revision}:{path}", raw=True)
        sha = hashlib.sha256(contents).hexdigest()
        a["preset"] = {"name": name, "path": path, "sha256": sha}
        pins = a.get("expected_preset_hashes", [])
        for expected in pins:
            if sha != expected:
                changes.append(
                    deviation("preset SHA-256", expected, sha, f"{revision}:{path}", f"{e['id']}/{side}")
                )
        flags = {}
        for line in contents.decode().split("\n"):
            key, separator, value = line.partition("=")
            if line and not line.startswith("#"):
                require(separator and key.startswith(("WINMAC_", "WINE")), f"invalid preset line in {path}")
                flags.setdefault(key, value)
        a["preset"]["workload_defaults"] = {key: value for key, value in flags.items() if key not in inputs}
        matches_operator = operator and operator["inputs"].get("WINMAC_SET") == name
        changes.extend(
            resolve_workload(
                e,
                side,
                a,
                flags,
                f"{revision}:{path}",
                compare_preset=bool(matches_operator and (not pins or sha in pins)),
            )
        )
    a, b = (arm.get("preset") for arm in e["arms"].values())
    if a and b and a["name"] == b["name"] and a["sha256"] != b["sha256"]:
        changes.append(
            deviation("preset SHA-256", a["sha256"], b["sha256"], "candidate revision", f"{e['id']}/B")
        )
    return changes


def track(spec):
    m = local.machine
    parser = runpy.run_path(str(m.runner))
    path = parser["resolve_track_path"](spec, m.virage_tracks)
    if Path(spec).is_absolute():
        require("include" not in tomllib.loads(path.read_text()), "custom tracks must be self-contained")
    try:
        passes = parser["load_track"](path, m.virage_tracks)
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError(f"invalid track {path}") from exc
    require(
        passes and all(not p.env and p.seconds > 5 for p in passes),
        "track requires timed passes without environment overrides",
    )
    return str(path), [{"zone": p.zone, "seconds": p.seconds} for p in passes]


def screening_threshold(e):
    if e["kind"] != "performance":
        return None, "Manual review required"
    if "threshold_percent" in e:
        return e["threshold_percent"], "Operator-supplied screening threshold"
    return None, "No calibrated threshold supplied"


def compiler_input(files, script, arm):
    """Use the fast path only for the known stock release build contract."""
    env = arm["env"]
    if (
        arm["runtime"] != "rosetta"
        or not arm["reuse_windows_build"]
        or arm["env"]["BRIDGE_DIR"] != "metal"
        or env.get("WINMAC_GPU", "metal") != "metal"
        or not {"Cargo.lock", "Cargo.toml"} <= files
    ):
        return None
    if not all(
        value in script
        for value in (
            "TARGET=x86_64-pc-windows-gnullvm",
            'cargo build --quiet --release -p winmac --target "$TARGET"',
            "cargo build --quiet --release -p winmac || return 1",
            'if [ -z "${_WINMAC_NATIVE_BUILT:-}" ]; then',
            'NATIVE_WINMAC="$target_dir/release/winmac"',
        )
    ):
        return None
    dxc = env.get("WINMAC_HELPER_DXC") or shutil.which("dxc", path=clean_env()["PATH"])
    if dxc:
        return dxc if Path(dxc).is_absolute() and os.access(dxc, os.X_OK) else None
    lib = (
        Path(env["WINE"]).parent
        / "../lib/external/D3DMetal.framework/Versions/A/Resources/libdxcompiler.dylib"
    )
    if lib.is_file() and "tools/macos/dxc-d3dmetal.sh" in files:
        return str(lib.resolve())
    return None


def prepare_plan(e, folder, build_tools):
    e["order"] = ["A1", "B1", "B2", "A2"]
    e["activation"] = (
        "Configuration comparison. Review the activation checks before attributing a feature effect."
        if any(c for c in e["arms"]["B"]["checks"] if "setting" not in c)
        else "Activation unknown. This compares whole configurations only. No optimization attribution."
    )
    for a in e["arms"].values():
        if "inputs" not in a:
            a["inputs"] = profile_inputs(e, {"overrides": a["env"]})
            a["setting_sources"] = {key: "saved request" for key in a["inputs"]}
    e.setdefault("configuration", {}).setdefault("deviations", [])
    for side, arm in e["arms"].items():
        if not arm["inputs"].get("WINMAC_SET") and "workload" not in arm:
            e["configuration"]["deviations"].extend(resolve_workload(e, side, arm))
    presets = inspect_presets(e, {side: (arm["store"], arm["revision"]) for side, arm in e["arms"].items()})
    e["configuration"]["deviations"].extend(presets)
    e["route"], e["passes"] = track(e["track"])
    e["duration"] = str(sum(p["seconds"] for p in e["passes"])) + "s"
    for key, a in e["arms"].items():
        e["planning_arm"] = key
        tree, cache = arm_paths(folder, e["id"], "{attempt}", key)
        a.update(tree=str(tree), cache=str(cache), overrides=a.pop("env"))
        a["mod"] = str(Path(e["raw"]) / "mod/virage.dll")
        a["base_profile"] = e["extends"]
        a["env"] = effective(a, tree, cache, build_tools)
        a["game"] = str(local.machine.game_exe.resolve())
        a["title_data"] = title_data.lock(a, local.machine.data_dir / local.machine.title_id)
        store = Path(a["store"])
        revision = a["revision"]
        scripts = {
            "tools/macos/" + name
            for name in ("repro-native.sh", "winmac.sh", "metal-bridge.sh", "gnullvm-cc.sh")
        }
        candidates = sorted(scripts | {"Cargo.toml", "Cargo.lock", "tools/macos/dxc-d3dmetal.sh"})
        files = set(git(store, "ls-tree", "-r", "--name-only", revision, "--", *candidates).splitlines())
        require(scripts <= files, f"{revision} lacks the required upstream macOS scripts")
        script = git(store, "show", f"{revision}:tools/macos/winmac.sh")
        a["reuse_windows_build"] = '[ -z "${_WINMAC_WIN_BUILT:-}" ] || return 0' in script
        a["compiler_input"] = compiler_input(files, script, a)
    drawables = {a["expected_drawable"] for a in e["arms"].values()}
    if len(drawables) == 1:
        e["drawable"] = next(iter(drawables))
    for field in ("source", "source_sha256", "saves_storage_sha256"):
        require(
            e["arms"]["A"]["title_data"][field] == e["arms"]["B"]["title_data"][field],
            "title data changed between arms during planning",
        )
    e.pop("planning_arm", None)


def resolve_with_retries(e, root, resolvers):
    request = copy.deepcopy(e)
    for n in range(e["retries"]["git"] + 1):
        try:
            resolve(e, root, resolvers)
            return
        except subprocess.SubprocessError as exc:
            if not transient(exc) or n >= e["retries"]["git"]:
                raise
            history = e.setdefault("git_retries", [])
            history.append(
                {
                    "phase": "resolution",
                    "arm": e.get("planning_arm", ""),
                    "classification": "retryable",
                    "exit": getattr(exc, "returncode", None),
                    "reason": diagnostic(exc),
                    "retries": n + 1,
                    "decision": "retry resolution",
                    "health": "not needed",
                    "cleanup": "no live resources",
                }
            )
            time.sleep(2**n)
            e.update(copy.deepcopy(request))


def build_jobs(e, tools):
    # Reserve memory for linking and divide CPU slots among the two arms
    # and their optional native prebuilders.
    if tools["ram"] < 48 * 2**30 or not all(a.get("compiler_input") for a in e["arms"].values()):
        return None
    tasks = 2 + sum(a["env"].get("WINMAC_NATIVE_PREBUILD") != "0" for a in e["arms"].values())
    return tools["logical_cpus"] // tasks or None


def prewarm_jobs(request, tools):
    cpus = tools["logical_cpus"]
    if request == "auto":
        # Follow the launcher's memory guard for smaller Macs.
        request = cpus if tools["ram"] >= 24 * 2**30 else min(cpus, 8 if cpus >= 8 else 4)
    require(request <= cpus, f"shader_jobs exceeds {cpus} logical CPUs")
    return {"only": request, "recent": 1}


def plan(rows, folder):
    build_tools = prerequisites(rows)
    local_defaults = rows[0].get("configuration", {}).get("local_defaults", {})
    resolvers = {}
    for e in rows:
        e.get("configuration", {}).pop("local_defaults", None)
        e["report"] = str(folder / (e["id"] + "-results.md"))
        e["raw"] = str(folder / "raw" / e["id"] / "{attempt}")
        phase = "resolution"
        start = time.monotonic()
        try:
            resolve_with_retries(e, folder.parents[1], resolvers)
            e["git_seconds"] = time.monotonic() - start
            phase = "planning"
            start = time.monotonic()
            prepare_plan(e, folder, build_tools)
        except (ValueError, subprocess.SubprocessError) as exc:
            # Invalid configurations and unsafe ownership remain planning errors.
            # Isolate unavailable revisions.
            if isinstance(exc, ValueError) and not str(exc).startswith(
                ("unknown or ambiguous revision", "missing local Git repository")
            ):
                raise
            reason = diagnostic(exc)
            if "no space left" in reason.lower() or "corrupt" in reason.lower():
                raise Halt(reason) from exc
            e["skip"] = {
                "phase": phase,
                "arm": e.get("planning_arm", ""),
                "classification": "retryable" if transient(exc) else "recoverable",
                "exit": getattr(exc, "returncode", None),
                "reason": reason,
                "retries": len(e.get("git_retries", [])),
                "decision": "skipped before gameplay",
                "health": "not needed",
                "cleanup": "no live resources",
            }
        finally:
            e["git_seconds" if phase == "resolution" else "planning_seconds"] = time.monotonic() - start
    tools = fingerprint(rows)
    seeds.pin(rows, tools)
    for e in rows:
        if "skip" not in e:
            e["prewarm_jobs"] = prewarm_jobs(e["shader_jobs"], tools)
            e["build_jobs"] = build_jobs(e, tools)
            for arm in e["arms"].values():
                arm["native_helper"] = (
                    bool(e["build_jobs"]) and arm["env"].get("WINMAC_NATIVE_PREBUILD") != "0"
                )
            e["threshold"], e["threshold_origin"] = screening_threshold(e)
    return {
        "version": 1,
        "queue": folder.name,
        "folder": str(folder),
        "machine": local.machine.snapshot(),
        "local_defaults": local_defaults,
        "experiments": rows,
        "tools": tools,
        "preparation": "--prewarm always --warmup always --max-warm-passes 1",
        "measured": "--prewarm off --warmup off --max-warm-passes 0",
        "stall_timeout": 300,
    }
