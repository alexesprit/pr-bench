"""Terminal views of queue snapshots. Rendering never drives the runner."""

import math
import re
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from rich.console import Console
from rich.live import Live
from rich.text import Text

from . import cache_stats
from .state import FINAL
from .timing import estimate


def clock(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


def tail(path):
    # Only inspect a small tail. Never print arbitrary log contents or game paths.
    try:
        if path.is_file() and not path.is_symlink():
            with path.open("rb") as stream:
                stream.seek(max(0, path.stat().st_size - 65536))
                return stream.read(65536).decode(errors="replace")
    except OSError:
        pass
    return ""


def activity(raw, stage, step, run, now):
    """Follow the existing adapter, warmup, and build logs, tolerating rotation."""
    if stage == "building":
        paths = [raw / f"{step}-{name}.log" for name in ("bridge", "build")]
        if step == "A+B":
            paths = [raw / f"{k}{suffix}-cargo.log" for k in "AB" for suffix in ("", "-native")]
    elif stage in ("warming", "measuring") and run:
        dest = raw / Path(run["path"]).name
        paths = [dest.with_suffix(".log")]
        if stage == "warming":
            paths.extend(
                dest / name for name in ("prewarm-only.log", "prewarm-recent.log", "warmup-1/winmac.log")
            )
            paths.append(dest.with_suffix(".offline.log"))
        paths.append(dest / "winmac.log")
    else:
        return []
    files = {}
    for path in paths:
        try:
            if path.is_file() and not path.is_symlink():
                files[path] = path.stat().st_mtime
        except OSError:
            continue
    if not files:
        return []
    latest = max(files, key=files.get)
    lines = [f"Log  {latest.relative_to(raw)}  ·  updated {clock(now - files[latest])} ago"]
    if stage == "building":
        return lines
    if latest.name.startswith("prewarm-"):
        text = tail(latest)
        counts = cache_stats.PROGRESS.findall(text)
        if counts:
            done, total, pct = counts[-1]
            lines.append(f"Shader prewarm  {done} / {total} containers  ·  {pct}%")
        else:
            lines.append("Shader prewarm" if latest.name == "prewarm-only.log" else "Recent pipelines")
        if dxil := cache_stats.DXIL.findall(text):
            cached, translated, refused = dxil[-1]
            lines.append(f"DXIL  {cached} cached · {translated} newly translated · {refused} refused")
    else:
        events = re.findall(
            r"\[([\dT:.Z+-]+)\] \[([\w-]+)\] event=(phase|finish|pipeline_wait|pipeline_ready) name=([\w-]+)",
            tail(paths[0]),
        )
        if events:
            stamp, launch, event, name = events[-1]
            try:
                elapsed = clock(now - datetime.fromisoformat(stamp).timestamp())
            except (ValueError, OverflowError, OSError):
                elapsed = "—"
            if event == "pipeline_wait":
                log = dest / ("warmup-1/winmac.log" if launch == "warmup-1" else "winmac.log")
                counts = re.findall(r"pace32 tick .*? pipes=(\d+)\b", tail(log))
                name = f"Waiting {name} flight · {counts[-1] if counts else '—'} pipelines pending"
            elif event == "pipeline_ready":
                name = f"Pipelines quiet {name} flight"
            lines.append(f"Runner  {launch}  ·  {name} {'finished' if event == 'finish' else elapsed}")
    return lines


class Frame:
    """Capture mutable queue fields on the caller thread, never in Rich's refresh thread."""

    def __init__(self, q):
        self.folder = q.folder
        self.at = time.time()
        self.eta = estimate(q.spec, q.jobs)
        self.elapsed = 0
        self.active = None
        self.counts = Counter(j["state"] for j in q.jobs.values())
        self.total = len(q.jobs)
        self.remaining = self.total - sum(self.counts[s] for s in FINAL)
        self.recent = []
        for e in q.spec["experiments"]:
            key = e["id"]
            j = q.jobs[key]
            attempts = j["attempts"]
            elapsed = sum(a.get("end", self.at) - a["start"] for a in attempts)
            self.elapsed += elapsed
            for f in [
                *e.get("git_retries", []),
                *([e["skip"]] if "skip" in e else []),
                *(f for a in attempts for f in a.get("failures", [])),
            ]:
                retry = f" · retries {f['retries']}" if f.get("retries") else ""
                self.recent.append(f"{key} {f.get('arm', '')} · {f['reason'][:90]}{retry} · {f['decision']}")
            if j["state"] in FINAL | {"pending", "interrupted"} or not attempts:
                continue
            a = attempts[-1]
            self.active = key
            self.stage = j["state"]
            self.step = j.get("step", "")
            self.since = j.get("stage_since", a["start"])
            self.cooldown = j.get("cooldown_until", 0)
            self.attempt = len(attempts)
            self.experiment = elapsed
            self.raw = Path(a["raw"])
            self.builds = set(a["builds"])
            self.checkpoints = list(a.get("checkpoint_events", []))
            self.gpu = list(j.get("gpu_events", []))
            self.build_jobs = e.get("build_jobs")
            self.compiling = [k for k, rec in a.get("compilers", {}).items() if "exit" not in rec]
            self.jobs = e.get("prewarm_jobs")
            policy = e.get("cache", {})
            self.seed = (j.get("seed_lock") or policy.get("locked") or {}).get(
                "id", policy.get("selection", policy.get("mode"))
            )
            self.reuse = [
                f"{k} {info.get('status', 'preparing')} {info.get('seconds', 0):.1f}s"
                for k, info in a.get("cache_reuse", {}).items()
            ]
            self.warm = [
                f"{r['label']} {r['end'] - r['start']:.0f}s · {cache_stats.summary(r)}"
                for r in a["runs"]
                if r.get("warm") and "end" in r
            ]
            self.retries = sum(n for k, n in a.get("retries", {}).items() if k.startswith("cold-"))
            self.order = e["order"]
            self.route = f"{Path(e['track']).name} · {e['duration']}"
            self.valid = [r["label"] for r in a["runs"] if r.get("valid") and not r.get("superseded")]
            self.valid.extend(
                k + "-prep-checkpoint"
                for k, v in j.get("checkpoint", {}).get("arms", {}).items()
                if v.get("ready")
            )
            self.run = dict(a["runs"][-1]) if a["runs"] else None
        self.stopped = any(j.get("stop") for j in q.jobs.values())
        self.finished = not self.active and (
            not self.remaining or self.stopped or self.counts["interrupted"] > 0
        )

    def render(self, now):
        delta = max(0, now - self.at) if self.active else 0
        c = self.counts
        view = Text()

        def line(text, style=""):
            view.append(" ".join(text.splitlines()) + "\n", style=style)

        line(
            f"WinMac  ·  {c['completed']}/{self.total} completed  ·  {c['failed']} failed  ·  {self.remaining} remaining",
            "bold cyan",
        )
        if c["inconclusive"] or c["skipped"]:
            line(f"{c['inconclusive']} inconclusive  ·  {c['skipped']} skipped")
        eta = f"~{clock(self.eta - delta)}" if self.eta is not None and self.eta > delta else "—"
        line(f"Queue elapsed  {clock(self.elapsed + delta)}  ·  Estimated left  {eta}")
        if self.active:
            step = self.step
            title = {
                "building": "Build",
                "warming": "Prepare caches",
                "measuring": "Measure",
                "preparing": "Prepare" if step.startswith("cache ") else "Prepare worktree",
                "checking": "Health checks",
                "analyzing": "Analyze",
                "cleaning": "Clean up",
            }[self.stage]
            if self.stage == "measuring" and step in self.order:
                step += f" ({self.order.index(step) + 1}/{len(self.order)})  ·  {self.route}"
            if step in ("A", "B"):
                step = {"A": "baseline (A)", "B": "candidate (B)"}[step]
            line(f"{self.active}  ·  attempt {self.attempt}  ·  {title} {step}".rstrip(), "bold")
            if self.gpu:
                event = self.gpu[-1]
                line(
                    f"{event['classification']} {event['arm']} · fault {event['number']} · GPU retries {sum(x['status'] == 'recovered' for x in self.gpu)} · {event['decision']}",
                    "yellow",
                )
            for note in self.checkpoints[-4:]:
                line(note, "cyan")
            line(
                f"Stage elapsed  {clock(now - self.since)}  ·  Experiment elapsed  {clock(self.experiment + delta)}"
            )
            if self.stage == "building" and self.step == "A+B":
                active = ", ".join(self.compiling) or "starting"
                line(f"Release  ·  {active}  ·  {self.build_jobs} jobs per Cargo process")
            if self.seed and self.stage in ("preparing", "warming", "measuring"):
                line(
                    "Seed  "
                    + self.seed
                    + "  ·  "
                    + "  ".join(self.reuse)
                    + f"  ·  cold retries {self.retries}"
                )
                for item in self.warm[-2:]:
                    line(item)
            if self.stage == "warming" and self.jobs:
                line(
                    f"Offline workers  ·  shader translation {self.jobs['only']}  ·  recent pipelines {self.jobs['recent']}"
                )
            if now < self.cooldown:
                line(f"Cooldown  {clock(math.ceil(self.cooldown - now))} left", "yellow")
            else:
                for item in activity(self.raw, self.stage, self.step, self.run, now):
                    line(item, "cyan")

            def mark(label, done, current):
                return ("✓ " if done else "● " if current else "○ ") + label

            line(
                "   ".join(
                    mark(
                        "Build " + k, k in self.builds, self.stage == "building" and k in self.step.split("+")
                    )
                    for k in "AB"
                )
                + "   "
                + "   ".join(
                    mark(
                        "Warm " + k,
                        any(v.startswith(k + "-prep") for v in self.valid),
                        self.stage == "warming" and self.step.startswith(k),
                    )
                    for k in "AB"
                )
            )
            line(
                "Measure  "
                + " → ".join(
                    mark(k, k in self.valid, self.stage == "measuring" and self.step == k) for k in self.order
                )
            )
            line(
                mark(
                    "Analyze",
                    self.stage == "cleaning" and all(k in self.valid for k in self.order),
                    self.stage == "analyzing",
                )
                + "   "
                + mark("Cleanup", False, self.stage == "cleaning")
            )
            line(
                f"Logs  {self.raw.relative_to(self.folder) if self.raw.is_relative_to(self.folder) else self.raw}/",
                "dim",
            )
        else:
            line(
                "Stopped"
                if self.stopped
                else "Interrupted"
                if c["interrupted"]
                else "Finished"
                if not self.remaining
                else "Waiting for execution"
            )
        for item in self.recent[-2:]:
            line(item[:160], "yellow")
        line(f"Results  {self.folder}", "dim")
        return view

    def __rich_console__(self, console, options):
        yield self.render(time.time())


@contextmanager
def display(q, *, auto_refresh=True):
    console = Console()
    if not console.is_terminal or console.is_dumb_terminal:
        yield None
        return
    with Live(
        Frame(q), console=console, refresh_per_second=1, auto_refresh=auto_refresh, transient=False
    ) as live:
        q.refresh = lambda: live.update(Frame(q), refresh=True)
        try:
            yield live
        finally:
            q.refresh = None


def watch(q):
    """Follow a fixed queue until completion, interruption or Ctrl-C."""
    with display(q, auto_refresh=False) as live:
        while True:
            frame = Frame(q)
            if live:
                live.update(frame, refresh=True)
            else:
                print(
                    time.strftime("[%Y-%m-%d %H:%M:%S]"), frame.render(time.time()).plain.rstrip(), flush=True
                )
            if frame.finished:
                break
            time.sleep(1)
            q.reload_if_changed()
    q.status()
