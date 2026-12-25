"""Strict version-one experiment input. Never interpret environment values."""

import math
import re
from pathlib import Path

import yaml


class Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        require(len(result) == len(node.value), "duplicate YAML key")
        return result


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def mapping(value, keys, where):
    require(isinstance(value, dict), f"{where} must be a mapping")
    for key in value:
        require(key in keys, f"unknown {where} key {key!r}")
    return value


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value)


DEFAULT = {
    "repository": "sahib453/WinMac",
    "track": "downtown",
    "runtime": "rosetta",
    "profile": "series-x",
    "cooldown_seconds": 35,
    "shader_jobs": "auto",
    "pipeline_quiet_seconds": 5,
    "pipeline_timeout_seconds": 90,
    "kind": "performance",
}
RETRIES = {"git": 2, "camera": 1, "cold": 4, "cpu": 1}
RETRY_LIMITS = RETRIES | {"git": 4}
RECOVERY = {"enabled": True, "cooldown_seconds": 120, "retries": 1, "consecutive_limit": 0}
CACHE = {"mode": "auto", "allow_copy_fallback": True}
CLEAN = {"worktrees": True, "shader_caches": True, "build_artifacts": True}
ARM = {"source_repo", "console", "fg", "revision", "env", "runtime", "checks"}
EXTRA = {
    "id",
    "pr",
    "provenance",
    "baseline",
    "candidate",
    "notes",
    "limitations",
}
RESERVED = re.compile(
    r"WINMAC_(?:.*(?:SHADER_WATCH|GPU_TIMES|DIAGNOSTIC|TRACE|DUMP|PROFILE|_PATH|_DIR|_ROOT|_LOG_FILE)"
    r"|PACE_.*|METAL_(?:CACHE.*|NO_CACHE|DLL|DYLIB|STATS|MEMLOG|CC|HITCH_MS|FPS_OVERLAY|DRAWABLE)"
    r"|CONFIG|GPU|HELPER_DXC|GAME.*|DATA.*|SAVES.*|CACHE.*|RENDER_SIZE|RENDER_SCALE|LLVM_MINGW|.*_DIAG.*|.*_LOG"
    r"|WINE.*|ARM64.*|BRIDGE.*|PREWARM.*|PREBUILD.*|MODS.*|KEYS|SET|MSC_LIB|CONSOLE|FRAME_RATE|METALFX_FG"
    r"|METAL4_CMD|RAY_QUERIES|RAY_EMPTY_PROGRAMS|OUTPUT|VIRTUAL_4K_UI|UPSCALER.*|FSR4.*|FIDELITYFX_METALFX"
    r"|LIVE_BUDGET|COMPUTE_WAIT_MS|LOG|METAL_DIRECT_INDIRECT_COMPUTE|METAL_CANONICAL_SPANS)$"
)


# Rendering controls are passed through literally, including those formerly frozen.
WORKLOAD = {
    "WINMAC_CONSOLE",
    "WINMAC_METALFX_FG",
    "WINMAC_FRAME_RATE",
    "WINMAC_SET",
    "RAYS",
    "WINMAC_OUTPUT",
    "WINMAC_RENDER_SIZE",
    "WINMAC_RENDER_SCALE",
    "WINMAC_UPSCALER",
    "WINMAC_UPSCALER_MODE",
    "WINMAC_FSR4",
    "WINMAC_FIDELITYFX_METALFX",
    "WINMAC_METAL_DRAWABLE",
    "WINMAC_VIRTUAL_4K_UI",
    "WINMAC_METAL4_CMD",
    "WINMAC_METAL_MTL4_COMPILER",
    "WINMAC_RAY_QUERIES",
    "WINMAC_RAY_EMPTY_PROGRAMS",
    "WINMAC_LIVE_BUDGET",
    "WINMAC_COMPUTE_WAIT_MS",
    "WINMAC_METAL_DIRECT_INDIRECT_COMPUTE",
    "WINMAC_METAL_CANONICAL_SPANS",
}
SIZE = r"[1-9]\d{0,4}x[1-9]\d{0,4}"
BUILTINS = ("series-x", "series-s", "explicit")


def layer(block):
    env = environment(block.get("env", {})).copy()
    for alias, key in (("console", "WINMAC_CONSOLE"), ("fg", "WINMAC_METALFX_FG")):
        if alias in block:
            require(key not in env, f"choose either {alias} or {key}")
            value = block[alias]
            if alias == "fg":
                require(type(value) is bool, "expected boolean fg")
                value = str(int(value))
            env[key] = value
    validate_workload(env)
    if "drawable" in block:
        require(matches(SIZE, block["drawable"]), "expected drawable WIDTHxHEIGHT")
    return env


def validate_workload(env):
    for k, values in {
        "WINMAC_CONSOLE": ("series-s", "series-x"),
        "WINMAC_METALFX_FG": ("0", "1"),
        "RAYS": ("0", "1", "compute"),
        "WINMAC_METAL_DISPLAY_SYNC": ("0", "1"),
        "WINMAC_METAL4_CMD": ("0", "1"),
        "WINMAC_METAL_MTL4_COMPILER": ("0", "1"),
        "WINMAC_FSR4": ("0", "1", "412"),
    }.items():
        require(k not in env or env[k] in values, f"invalid {k}")
    for k in ("WINMAC_OUTPUT", "WINMAC_RENDER_SIZE"):
        require(k not in env or matches(SIZE, env[k]), f"invalid {k}")
    if "WINMAC_RAY_QUERIES" in env:
        require(
            matches(r"0|1|[0-9a-f]{16}(?:,[0-9a-f]{16})*", env["WINMAC_RAY_QUERIES"]), "invalid ray selection"
        )
    if "WINMAC_RENDER_SCALE" in env:
        require("WINMAC_RENDER_SIZE" not in env, "render size would override render scale")
        scale = env["WINMAC_RENDER_SCALE"]
        require(matches(r"[0-9]+(?:\.[0-9]+)?", scale) and 0.2 <= float(scale) <= 2, "invalid render scale")
    if "WINMAC_METAL_DRAWABLE" in env:
        require(
            env["WINMAC_METAL_DRAWABLE"] in ("", "game") or matches(SIZE, env["WINMAC_METAL_DRAWABLE"]),
            "invalid forced drawable",
        )
    cap = env.get("WINMAC_FRAME_RATE", "0")
    require(
        cap == "0" or (matches(r"[1-9][0-9]{1,2}", cap) and int(cap) <= 240),
        "invalid FPS cap, expected 0 or 10..240",
    )
    require(env.get("WINMAC_SETTINGS_MENU", "1") not in ("", "0"), "settings loader disabled")
    require("WINMAC_SET" not in env or matches("[a-zA-Z0-9_-]*", env["WINMAC_SET"]), "invalid switch set")


def environment(data):
    require(isinstance(data, dict), "env must be a mapping")
    for k, v in data.items():
        require(
            (k == "RAYS" or matches(r"WINMAC_[A-Z0-9_]+", k))
            and (k in WORKLOAD or not RESERVED.fullmatch(k))
            and not re.search("SHADER_WATCH|GPU_TIMES|DIAGNOSTIC|TRACE|DUMP|PROFIL", k),
            f"unsafe or diagnostic key {k!r}",
        )
        require(matches(r"[^\x00\r\n]*", v), f"quote {k} as a single line string")
    return data


def arm(raw, side, common, base=None):
    part = mapping(raw.get(side, {}), ARM, side)
    a = {"runtime": part.get("runtime", common["runtime"])}
    require(a["runtime"] in ("rosetta", "arm64-crossarch", "arm64-fex"), "invalid runtime")
    if "revision" in part:
        rev = part["revision"]
        require(matches(r"[a-zA-Z0-9][a-zA-Z0-9_./-]*", rev) and ".." not in rev, "invalid revision")
        a["revision"] = rev
    a["env"] = common["env"] | layer(part)
    if "source_repo" in part:
        require("revision" in part, "source_repo requires an explicit revision")
        a["source_repo"] = repository(part["source_repo"], base)
    checks = part.get("checks", [])
    require(isinstance(checks, list), "checks must be a list")
    for c in checks:
        mapping(c, {"log", "setting", "equals", "counter", "min"}, "check")
        if set(c) == {"setting", "equals"}:
            require(
                matches("WINMAC_[A-Z0-9_]+", c["setting"]) and isinstance(c["equals"], str),
                "invalid effective setting check",
            )
        elif set(c) == {"counter", "min"}:
            require(
                matches(r"[A-Za-z0-9_.-]+", c["counter"])
                and type(c["min"]) in (int, float)
                and math.isfinite(c["min"]),
                "invalid counter",
            )
        else:
            require(set(c) == {"log"} and matches(r"[^\r\n]+", c["log"]), "invalid log check")
    return a | {"checks": checks}


def repository(value, base):
    if isinstance(value, str) and value.startswith(("/", "./", "../", "~/")):
        path = Path(value).expanduser()
        require(path.is_absolute() or base is not None, "relative repository needs a configuration file")
        return str((path if path.is_absolute() else base / path).resolve())
    require(
        matches(r"[\w.-]+/[\w.-]+", value) and all(s not in (".", "..") for s in value.split("/")),
        "invalid repository",
    )
    return value


def cache_policy(value):
    mapping(value, set(CACHE) | {"seed"}, "cache")
    if "mode" in value:
        require(value["mode"] in ("auto", "seeded", "cold"), "unknown cache mode")
    if "seed" in value:
        require(value.get("mode") != "cold", "cold mode cannot specify a seed")
        require(matches("[A-Za-z0-9][A-Za-z0-9_-]{0,79}", value["seed"]), "invalid seed name")
    require(type(value.get("allow_copy_fallback", True)) is bool, "allow_copy_fallback must be boolean")
    return value


def full_sha(value):
    return matches(r"[0-9a-f]{40}", value)


def provenance(pr, raw):
    fields = {"url", "title", "original_head", "upstream_main", "dependencies", "adaptations"}
    mapping(raw, fields, "provenance")
    require(
        matches(r"https://github\.com/[\w.-]+/[\w.-]+/pull/" + str(pr), raw.get("url")),
        "expected GitHub PR URL matching the PR number",
    )
    require(
        full_sha(raw.get("original_head")) and full_sha(raw.get("upstream_main")),
        "expected full provenance SHAs",
    )
    require(matches(r"[^\r\n]+", raw.get("title")), "expected PR title")
    notes = raw.get("adaptations")
    require(
        isinstance(notes, list) and all(matches(r"[^\r\n]+", note) for note in notes),
        "expected adaptation notes",
    )
    deps = raw.get("dependencies")
    require(isinstance(deps, list), "expected applied dependencies")
    seen = set()
    for dep in deps:
        mapping(dep, {"pr", "original_head", "applied_revision"}, "dependency")
        number = dep.get("pr")
        require(
            type(number) is int and number > 0 and number != pr and number not in seen,
            "invalid dependency PR",
        )
        require(
            full_sha(dep.get("original_head")) and full_sha(dep.get("applied_revision")),
            "expected full dependency SHAs",
        )
        seen.add(number)
    return raw | {"number": pr}


def load(source, base=None):
    doc = mapping(
        yaml.load(source, Loader=Loader), {"version", "defaults", "experiments", "profiles"}, "root"
    )
    require(type(doc.get("version")) is int and doc["version"] == 1, "expected version 1")
    profiles = doc.get("profiles", {})
    require(isinstance(profiles, dict), "profiles must be a mapping")
    for name, profile in profiles.items():
        require(matches("[A-Za-z][A-Za-z0-9_-]*", name) and name not in BUILTINS, "invalid profile name")
        mapping(profile, {"extends", "env", "console", "fg", "drawable"}, "profile")
        require(profile.get("extends", "explicit") in BUILTINS, "invalid profile base")
        layer(profile)
    keys = set(DEFAULT) | {
        "gpu_recovery",
        "cache",
        "cleanup",
        "retries",
        "env",
        "fg",
        "console",
        "drawable",
        "threshold_percent",
    }
    defaults = mapping(doc.get("defaults", {}), keys, "defaults")
    base_cache = CACHE | cache_policy(defaults.get("cache", {}))
    rows = doc.get("experiments")
    require(isinstance(rows, list) and rows, "empty experiments")
    result = []
    names = set()
    for raw in rows:
        mapping(raw, keys | EXTRA, "experiment")
        for block in (defaults, raw):
            opts = DEFAULT | block
            repository(opts["repository"], base)
            track = opts["track"]
            require(
                track in ("downtown", "reference") or matches(r".+\.toml", track),
                "invalid track",
            )
            require(
                isinstance(opts["profile"], str)
                and (opts["profile"] in BUILTINS or opts["profile"] in profiles),
                "unknown benchmark profile",
            )
            if "threshold_percent" in opts:
                t = opts["threshold_percent"]
                require(
                    type(t) in (int, float) and math.isfinite(t) and t > 0,
                    "expected positive threshold_percent",
                )
            require(
                type(opts["cooldown_seconds"]) is int and 35 <= opts["cooldown_seconds"] <= 3600,
                "cooldown must be 35..3600 seconds",
            )
            jobs = opts["shader_jobs"]
            quiet, timeout = opts["pipeline_quiet_seconds"], opts["pipeline_timeout_seconds"]
            require(
                type(quiet) is int and 1 <= quiet <= 60,
                "pipeline_quiet_seconds must be 1..60 for verified preparation",
            )
            require(
                type(timeout) is int and max(14, quiet) < timeout <= 120,
                "pipeline_timeout_seconds must exceed 14 and the quiet period, up to 120",
            )
            require(
                jobs == "auto" or (type(jobs) is int and jobs >= 1),
                "shader_jobs must be auto or a positive integer",
            )
            require(opts["kind"] in ("performance", "correctness", "image-quality"), "invalid kind")
            require(
                all(type(v) is bool for v in mapping(block.get("cleanup", {}), CLEAN, "cleanup").values()),
                "cleanup flags must be boolean",
            )
            policy = RECOVERY | mapping(block.get("gpu_recovery", {}), RECOVERY, "gpu_recovery")
            require(type(policy["enabled"]) is bool, "gpu_recovery.enabled must be boolean")
            for name, low, high in (
                ("retries", 0, 1),
                ("consecutive_limit", 0, 5),
                ("cooldown_seconds", 35, 3600),
            ):
                require(
                    type(policy[name]) is int and low <= policy[name] <= high, f"invalid gpu_recovery.{name}"
                )
            for name, count in mapping(block.get("retries", {}), RETRIES, "retries").items():
                require(
                    type(count) is int and 0 <= count <= RETRY_LIMITS[name],
                    f"invalid retry bound for {name}",
                )
            arm({}, "baseline", opts | {"env": {}})
        pr = raw.get("pr")
        require("pr" not in raw or type(pr) is int and pr > 0, "invalid PR number")
        require(("provenance" in raw) == bool(pr), "PR entries require preparation provenance")
        name = f"pr-{pr}" if pr else raw.get("id")
        require(
            matches("[A-Za-z0-9][A-Za-z0-9_-]{0,79}", name)
            and name.lower() not in names
            and (not pr or "id" not in raw),
            "missing, invalid or duplicate id/PR",
        )
        names.add(name.lower())
        e = DEFAULT | defaults | raw
        e["repository"] = repository(e["repository"], base)
        e["retries"] = RETRIES | defaults.get("retries", {}) | raw.get("retries", {})
        e["gpu_recovery"] = RECOVERY | defaults.get("gpu_recovery", {}) | raw.get("gpu_recovery", {})
        e["cache"] = base_cache | cache_policy(raw.get("cache", {}))
        if e["cache"]["mode"] == "cold":
            require("seed" not in raw.get("cache", {}), "cold experiment cannot specify a seed")
            e["cache"].pop("seed", None)
        require(e["cache"]["mode"] != "seeded" or "seed" in e["cache"], "seeded mode requires a seed")
        e["cleanup"] = CLEAN | defaults.get("cleanup", {}) | raw.get("cleanup", {})
        custom = profiles.get(e["profile"], {})
        e["extends"] = e["profile"] if e["profile"] in BUILTINS else custom.get("extends", "explicit")
        e["env"] = layer(custom) | layer(defaults) | layer(raw)
        e["drawable"] = e.get("drawable", custom.get("drawable"))
        if e["track"].endswith(".toml"):
            path = Path(e["track"]).expanduser()
            require(path.is_absolute() or base is not None, "relative track needs a configuration file")
            e["track"] = str((path if path.is_absolute() else base / path).resolve())
        arms = {k: arm(raw, side, e, base) for k, side in zip("AB", ("baseline", "candidate"))}
        require(arms["A"]["runtime"] == arms["B"]["runtime"], "lab forbids mixing runtimes")
        require(
            all("revision" in a for a in arms.values()), "supply explicit baseline and candidate revisions"
        )
        pull = None
        if pr:
            require(all(full_sha(a["revision"]) for a in arms.values()), "prepared PR arms require full SHAs")
            pull = provenance(pr, e["provenance"])
        require(all(isinstance(e.get(k, ""), str) for k in ("notes", "limitations")), "expected text notes")
        item = {
            k: e[k]
            for k in (
                "repository",
                "track",
                "profile",
                "extends",
                "drawable",
                "threshold_percent",
                "cooldown_seconds",
                "shader_jobs",
                "pipeline_quiet_seconds",
                "pipeline_timeout_seconds",
                "cache",
                "cleanup",
                "retries",
                "gpu_recovery",
                "kind",
                "notes",
                "limitations",
            )
            if k in e
        }
        result.append(item | {"id": name, "pr": pr, "arms": arms} | ({"pull": pull} if pull else {}))
    return result
