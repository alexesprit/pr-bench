"""Private per-arm title data. Shared saves and settings are read-only inputs."""

import hashlib
import os
import re
import shutil
import stat
from pathlib import Path

from . import paths
from .config import require
from .failures import Halt

# WinMac's settings loader looks up keys independently of the INI section.
PICTURE = {
    "frame_rate": ("WINMAC_FRAME_RATE",),
    "frame_counter": ("WINMAC_METAL_FPS_OVERLAY",),
    "upscaler": ("WINMAC_FIDELITYFX_METALFX", "WINMAC_UPSCALER", "WINMAC_FSR4"),
    "frame_generation": ("WINMAC_METALFX_FG",),
    "frame_generation_cleanup": ("WINMAC_METALFX_FG_CLEAN",),
    "present_filter": ("WINMAC_METAL_PRESENT_FILTER",),
    "display_mode": ("WINMAC_METAL_DRAWABLE", "WINMAC_OUTPUT"),
    "preferred_display": ("WINMAC_METAL_DRAWABLE",),
    **{
        k: ("WINMAC_" + k.upper(),)
        for k in (
            "first_person",
            "first_person_fov",
            "vignette",
            "dark_edges",
            "depth_of_field",
            "heat_haze",
            "aim_vignette",
            "motion_blur",
            "motion_blur_limit",
            "motion_blur_scale",
        )
    },
}


def windows(root):
    require(root.is_absolute() and not re.search(r"[\\:\r\n]", str(root)), "invalid Wine data path")
    return "Z:" + str(root).replace("/", "\\")


def settings(source, profile, env):
    """Series X calibration explicitly disabled motion blur."""
    choices = {}
    for k, keys in PICTURE.items():
        if any(key in env for key in keys):
            choices[k] = "default"
        elif profile == "series-x":
            choices[k] = "off" if k == "motion_blur" else "default"

    lines, changes = [], {}
    for line in source.splitlines():
        key, sep, raw = line.partition("=")
        key = key.strip()
        if sep and key in choices:
            value = re.split(r"[;#]", raw, maxsplit=1)[0].strip()
            if value.lower() != choices[key]:
                changes[key] = {"saved": value, "benchmark": choices[key]}
            # Drop every duplicate, including entries outside [picture].
            continue
        lines.append(line)
    fixed = [f"{k} = {v}" for k, v in choices.items() if v != "default"]
    if fixed:
        if "[picture]" not in lines:
            lines.append("[picture]")
        start = lines.index("[picture]") + 1
        lines[start:start] = fixed
    return ("\n".join(lines) + "\n").encode(), changes


def read_settings(source):
    path = source / "settings.ini"
    require(source.is_dir() and source.resolve() == source, f"unsafe or missing title data {source}")
    if not path.exists() and not path.is_symlink():
        return ""
    require(path.is_file() and not path.is_symlink(), f"unsafe title settings {path}")
    return path.read_text(encoding="utf-8-sig")


def contents(root, dest=None):
    """Hash the directory structure and contents, never copy temp, logs or links."""
    result = hashlib.sha256()
    device = root.stat().st_dev

    def visit(path):
        st = path.lstat()
        if st.st_dev != device or not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            raise Halt(f"unsafe title data entry {path}")
        rel = path.relative_to(root)
        result.update(os.fsencode(rel) + b"\0")
        if stat.S_ISDIR(st.st_mode):
            result.update(b"d")
            if dest is not None:
                (dest / rel).mkdir(mode=0o700)
            for item in sorted(path.iterdir()):
                visit(item)
        else:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as src:
                require(os.path.samestat(st, os.fstat(src.fileno())), f"title data changed {path}")
                if dest is not None:
                    with (dest / rel).open("xb") as dst:
                        shutil.copyfileobj(src, dst)
                    src.seek(0)
                result.update(b"f" + hashlib.file_digest(src, "sha256").digest())

    for name in ("saves", "storage"):
        path = root / name
        if path.exists() or path.is_symlink():
            visit(path)
    return result.hexdigest()


def lock(arm, source):
    paths.machine.validate_source(source)
    text = read_settings(source)
    data, changes = settings(text, arm["base_profile"], arm.get("workload", {}) | arm["env"])
    return {
        "source": str(source),
        "source_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "settings_sha256": hashlib.sha256(data).hexdigest(),
        "saves_storage_sha256": contents(source),
        "changes": changes,
    }


def prepare(arm, root):
    locked = arm["title_data"]
    source = Path(locked["source"])
    if arm["env"]["WINMAC_DATA_DIR"] != windows(root) or root.is_relative_to(source):
        raise Halt("invalid private data root")
    text = read_settings(source)
    data, _ = settings(text, arm["base_profile"], arm.get("workload", {}) | arm["env"])
    if hashlib.sha256(text.encode()).hexdigest() != locked["source_sha256"]:
        raise Halt("shared settings changed since planning")
    title = root / paths.machine.title_id
    title.mkdir(mode=0o700)
    if contents(source, title) != locked["saves_storage_sha256"]:
        raise Halt("save or storage inputs changed since planning")
    with (title / "settings.ini").open("xb") as f:
        f.write(data)
    with (root / "winmac.toml").open("x") as f:
        f.write("# Benchmark inputs are set by the locked environment.\n")
    verify(arm, root)


def verify(arm, root):
    path = root / paths.machine.title_id / "settings.ini"
    config = root / "winmac.toml"
    if (
        arm["env"]["WINMAC_DATA_DIR"] != windows(root)
        or config.resolve() != config
        or not config.is_file()
        or config.stat().st_nlink != 1
        or config.read_text() != "# Benchmark inputs are set by the locked environment.\n"
        or path.resolve() != path
        or not path.is_file()
        or path.stat().st_nlink != 1
        or hashlib.sha256(path.read_bytes()).hexdigest() != arm["title_data"]["settings_sha256"]
        or contents(path.parent) != arm["title_data"]["saves_storage_sha256"]
    ):
        raise Halt(f"private settings or title data drifted at {root}")
