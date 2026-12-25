"""Machine-local configuration shared by every command and experiment."""

import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

from .config import (
    Loader,
    load,
    mapping,
    matches,
    merge_settings,
    profile_definitions,
    require,
    settings_block,
    validate_settings,
)

DEFAULT_TITLE = "7952987A"
DATABASE = "queues.sqlite3"
PATH_KEYS = {
    "application_dir",
    "cache_dir",
    "runner_dir",
    "virage_tracks",
    "virage_mod",
    "virage_preparation_mod",
    "game_exe",
    "data_dir",
    "wine",
    "wine_prefix",
    "metal_converter",
    "fsr4_root",
}


def support_dir():
    return Path.home().resolve() / "Library/Application Support/winmac-pr-bench"


def lease_path():
    # A single per-user lease, even when selecting alternate application roots.
    return support_dir() / "execution.lock"


@dataclass(frozen=True)
class Machine:
    application_dir: Path = field(default_factory=support_dir)
    cache_dir: Path = field(default_factory=lambda: Path.home().resolve() / "Library/Caches/winmac-pr-bench")
    runner_dir: Path | None = None
    virage_tracks: Path | None = None
    virage_mod: Path | None = None
    virage_preparation_mod: Path | None = None
    game_exe: Path | None = None
    wine: Path | None = None
    wine_prefix: Path | None = None
    metal_converter: Path | None = None
    fsr4_root: Path | None = None
    data_dir: Path | None = None
    title_id: str = DEFAULT_TITLE
    defaults: dict = field(default_factory=dict)
    profiles: dict = field(default_factory=dict)

    @property
    def runner(self):
        return self.runner_dir / "run-bench-mac.py"

    @property
    def scorer(self):
        return self.runner_dir / "score-bench-log.py"

    def snapshot(self):
        return {
            k: str(v) if v is not None else None
            for k, v in asdict(self).items()
            if k in PATH_KEYS or k == "title_id"
        }

    def experiments(self, file):
        file = file.expanduser().resolve(strict=True)
        return load(
            file.read_text(), base=file.parent, local_defaults=self.defaults, local_profiles=self.profiles
        )

    def validate_source(self, source):
        for root in (self.application_dir, self.cache_dir):
            require(not overlaps(root, source), f"writable directory {root} overlaps title data {source}")


machine = Machine()


def overlaps(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def absolute(value, key, base=None):
    require(isinstance(value, str) and value.strip(), f"expected a path for {key}")
    require(not any(c in value for c in ("\0", "\n", "\r", "{attempt}")), f"invalid path for {key}")
    try:
        path = Path(value).expanduser()
    except RuntimeError as exc:
        raise ValueError(f"invalid home directory for {key}") from exc
    if base is not None:
        path = base / path
    require(path.is_absolute(), f"{key} must be an absolute path")
    return Path(os.path.normpath(path))


def search_path():
    return os.pathsep.join(dict.fromkeys(p for p in os.get_exec_path() if Path(p).is_absolute()))


def config_path():
    key = "WINMAC_PR_BENCH_CONFIG"
    return (
        absolute(os.environ[key], key)
        if key in os.environ
        else Path.home() / ".config/winmac-pr-bench/config.yaml"
    )


def load_machine(*, policy=True):
    file = config_path()
    doc = {}
    if "WINMAC_PR_BENCH_CONFIG" in os.environ or file.exists() or file.is_symlink():
        require(file.is_file(), f"machine configuration does not exist: {file}")
        doc = mapping(
            yaml.load(file.read_text(), Loader=Loader),
            {"version", "paths", "title_id", "defaults", "profiles"},
            "local configuration",
        )
        version = doc.get("version")
        require(type(version) is int and version == 1, "expected machine configuration version 1")
    raw = mapping(doc.get("paths", {}), PATH_KEYS, "paths")
    values = {k: absolute(v, k, file.parent) for k, v in raw.items()}
    title = doc.get("title_id", DEFAULT_TITLE)
    require(matches(r"[0-9a-fA-F]{8}", title), "title_id must be a quoted eight-digit hex string")
    defaults = profiles = None
    if policy:
        defaults = settings_block(doc.get("defaults", {}), file.parent, "local defaults")
        profiles = profile_definitions(doc.get("profiles", {}))
        validate_settings(merge_settings(defaults), profiles, file.parent)
    result = Machine(**values, title_id=title.upper(), defaults=defaults or {}, profiles=profiles or {})
    inputs = [
        result.runner_dir,
        result.virage_tracks,
        result.virage_mod,
        result.virage_preparation_mod,
        result.wine_prefix,
        result.data_dir,
        result.fsr4_root,
        result.game_exe.parent if result.game_exe else None,
        result.wine.parent.parent if result.wine else None,
        result.metal_converter,
    ]
    for root in (result.application_dir, result.cache_dir):
        require(root.resolve() == root and root != root.parent, f"unsafe writable directory {root}")
        for source in inputs:
            if source:
                require(not overlaps(root, source.resolve()), f"{root} overlaps configured input {source}")
        require(not root.exists() or root.is_dir(), f"expected directory {root}")
    require(
        not overlaps(result.application_dir, result.cache_dir), "application and cache directories overlap"
    )
    if result.wine_prefix:
        require(
            result.wine_prefix.resolve() == result.wine_prefix
            and result.wine_prefix != result.wine_prefix.parent,
            "wine_prefix must be a dedicated benchmark prefix with a canonical path",
        )
        for source in inputs:
            if source and source != result.wine_prefix:
                require(
                    not overlaps(result.wine_prefix, source.resolve()),
                    f"wine_prefix overlaps configured input {source}",
                )
    return result


def check_plan(spec):
    changed = [k for k, v in machine.snapshot().items() if spec["machine"].get(k) != v]
    require(
        not changed,
        f"machine settings changed since planning ({', '.join(changed)}), restore them or replan",
    )


def data_root():
    return machine.application_dir


def arm_paths(folder, experiment, attempt, key):
    relative = Path(experiment) / str(attempt) / key
    tree = folder.parents[1] / "worktrees" / folder.name / relative / "tree"
    cache = machine.cache_dir / ("pr-bench-" + folder.name) / relative
    return tree, cache
