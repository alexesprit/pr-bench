"""Stage and verify external VIrage benchmark inputs."""

import itertools
import json
import shutil

from . import paths
from .config import require
from .plan import digest


def dll(raw, quiet=True):
    return raw / ("warmup-mod" if quiet else "mod") / "virage.dll"


def stage(raw, files):
    """Copy the two locked external DLLs into the runner's isolated directories."""
    hashes = {}
    for quiet, source in ((False, paths.machine.virage_mod), (True, paths.machine.virage_preparation_mod)):
        expected = files[str(source)]
        dest = dll(raw, quiet)
        require(dest.resolve() == dest, "unsafe benchmark mod destination")
        dest.parent.mkdir()
        with source.open("rb") as src, dest.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        require(digest(dest) == expected, f"external VIrage DLL changed since planning: {source}")
        hashes["quiet" if quiet else "standard"] = expected
    return hashes


def options(e):
    return {
        "WINMAC_PACE_32": "1",
        "PRBENCH_QUIET": str(e["pipeline_quiet_seconds"]),
        "PRBENCH_TIMEOUT": str(e["pipeline_timeout_seconds"]),
    }


def verify(e, dest, record):
    """Require both preparation launches to have passed every wait in order."""
    waits = record["pipeline_waits"] = []
    count = len(e["passes"])
    for folder in (dest / "warmup-1", dest):
        meta = json.loads((folder / "run-meta.json").read_text())
        require(
            meta["mod_dll"] == str(dll(dest.parent))
            and all(meta["env_overrides"].get(k) == v for k, v in options(e).items()),
            "configured VIrage preparation DLL or pipeline settings missing from runner evidence",
        )
        markers = json.loads((folder / "phase-markers.json").read_text())
        pattern = [
            ("phase", "warmup"),
            ("pipeline_wait", "before"),
            ("pipeline_ready", "before"),
            ("phase", "flight"),
            ("finish", "flyover"),
            ("pipeline_wait", "after"),
            ("pipeline_ready", "after"),
        ]
        events = [
            m for m in markers if m["event"].startswith("pipeline_") or (m["event"], m["name"]) in pattern
        ]
        require(
            [(m["event"], m["name"]) for m in events] == pattern * count
            and (markers[-1]["event"], markers[-1]["name"]) == ("finish", "session"),
            "missing or unordered pipeline readiness evidence from the configured VIrage preparation DLL",
        )
        for start, end in itertools.pairwise(events):
            if start["event"] != "pipeline_wait":
                continue
            require(start["qpc_hz"] == end["qpc_hz"] > 0, "invalid pipeline wait clock")
            seconds = (end["qpc_ticks"] - start["qpc_ticks"]) / end["qpc_hz"]
            minimum = max(e["pipeline_quiet_seconds"], 14 if start["name"] == "before" else 0)
            require(minimum <= seconds <= e["pipeline_timeout_seconds"] + 1, "invalid pipeline wait duration")
            waits.append({"launch": folder.name, "stage": start["name"], "seconds": seconds})
