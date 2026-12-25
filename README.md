# winmac-pr-bench

Experimental research tooling for comparing two committed WinMac configurations on one Apple Silicon Mac. Prepare the revisions and choose a workload first. The CLI locks those inputs, builds each arm in a managed checkout, verifies preparation, runs four independent launches in A1 → B1 → B2 → A2 order, and retains the scores and evidence.

[WinMac](https://github.com/sahib453/WinMac) provides the runtime and macOS build and launch scripts. [winmac-bench-macos](https://github.com/dartersfloss/winmac-bench-macos) provides the route runner and scorer. [VIrage](https://github.com/VIrage-bench/VIrage) provides the route definitions and benchmark mod. Use only trusted checkouts and revisions. Their scripts and binaries run with your user permissions.

## Install

Use Python 3.11 or newer. Install from a source checkout into a dedicated environment or use uv's tool installer.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/winmac-pr-bench --help
```

You can run the installed entry point from any directory. Run `.venv/bin/python -m pip uninstall winmac-pr-bench` to uninstall it. Queue records, caches and reports live outside the Python environment. PyYAML and Rich are the only direct Python dependencies.

## Local prerequisites

- Apple Silicon macOS with native arm64 Python, Git 2.31+, Xcode Command Line Tools and the toolchain required by the selected WinMac revisions. Install the required Rust toolchain and `x86_64-pc-windows-gnullvm` target. Put Homebrew, Cargo, Rust and the Windows bridge compiler on `PATH`. The bridge and Windows linker use Homebrew `mingw-w64`, `llvm` and `lld`.
- A compatible, signed WinMac Wine installation, the arm64-capable Metal Shader Converter library, a **dedicated benchmark Wine prefix**, and your own game executable and title data. Set up the runtime using WinMac's upstream documentation before configuring the tool. Rosetta builds require Rosetta 2 and `x86_64-w64-mingw32-gcc`. Native Wine is experimental and requires macOS 27+, the corresponding CrossArchitecture or FEX runtime, and `arm64ec-w64-mingw32-clang`. Use one Wine architecture per machine configuration.
- Install winmac-bench-macos at `780ed76be2f0a959bb4e86ccc864ddbc22c97ecc` and provide a compatible external VIrage mod pack or installation. The compatible local benchmark setup used VIrage v0.7.3 at `051e97eaab99fe924df185c4359494193c92dad2`. Supply track files and two prebuilt DLL selections, one for measurement and one that emits pipeline readiness evidence during preparation.
- For FSR 4 workloads, provision its runtime using WinMac's instructions and set `paths.fsr4_root`. GPU recovery requires Rosetta, Metal 4, a Metal 4 SDK, MinGW and readable macOS unified logs. Recovery without positive probe evidence stops the queue.
- Budget for full Git object stores, up to two concurrent arm builds, private title data, caches and raw evidence. Live execution checks for 10 GiB of free space, AC power, thermal pressure, Wine processes and AGX memory. APFS on the same volume allows copy-on-write cache reuse.

See [WinMac macOS setup](https://github.com/sahib453/WinMac/blob/main/docs/macos.md) and [the runner's requirements](https://github.com/dartersfloss/winmac-bench-macos/tree/780ed76be2f0a959bb4e86ccc864ddbc22c97ecc).

## Configure and plan

Copy [config.yaml.example](config.yaml.example) to `~/.config/winmac-pr-bench/config.yaml` and fill in the paths. Alternatively, set `WINMAC_PR_BENCH_CONFIG` to an absolute filename. Paths in the file support `~` and resolve relative to the file. The state defaults to `~/Library/Application Support/winmac-pr-bench` and the arm caches default to `~/Library/Caches/winmac-pr-bench`. Keep both writable roots separate from each other, the Wine and game installations, and the title data. `data_dir` is the parent of the title ID folder. WinMac's default title ID is `7952987A`.


Point `paths.virage_tracks` at the mod pack's track directory, `paths.virage_mod` at the measurement DLL, and `paths.virage_preparation_mod` at the preparation DLL. Use DLLs compatible with the selected Wine runtime. For an existing Rosetta setup, select its working benchmark DLL and its existing pipeline-ready preparation DLL. The CLI pins the checksums and stages copies for each attempt.

The preparation DLL must support the runner's `PRBENCH_QUIET` and `PRBENCH_TIMEOUT` settings and emit ordered `pipeline_wait` and `pipeline_ready` events before and after every flight in both live warmup and validation. These events must certify a continuous interval with zero pending pipelines using fresh WinMac `WINMAC_PACE_32` telemetry. The CLI checks the selected DLL, settings, event order, and elapsed time. Missing or invalid evidence prevents measurement. A stock DLL that lacks these events cannot serve as the preparation DLL. The quiet interval is required and defaults to five seconds.

```sh
winmac-pr-bench doctor ~/benchmarks/experiments.yaml
winmac-pr-bench validate ~/benchmarks/experiments.yaml
winmac-pr-bench plan ~/benchmarks/experiments.yaml
winmac-pr-bench --queue QUEUE_ID resume
```

[PREPARE.md](PREPARE.md) describes how to prepare PRs. [Examples](examples) cover explicit integrations, local revisions, custom workload settings and cache snapshots. `validate` is a schema check. `doctor FILE` checks installed prerequisites and the Rust toolchains selected by local pinned revisions without building or starting Wine. Use the Rustup proxies for Cargo and rustc. With no YAML, `doctor` checks the toolchain selected in the current directory. `plan` imports pinned Git objects and records source, tool and workload fingerprints without running a benchmark. `run FILE` combines planning and execution, using the current matching unstarted plan when available.

Each experiment names a repository (a GitHub `owner/repo`, or a local path starting with `./`, `../`, `~/` or `/`) and explicit baseline and candidate revisions. PR rows require two full SHAs and preparation provenance. Experiment YAML paths resolve from the YAML file. Per-arm `source_repo` can name a different read-only Git source. Local changes must be committed before planning.

The default workload is `series-x` on the 60-second Downtown route with frame generation off and a 35-second cooldown. `series-s` uses a lighter rendering profile. `explicit` starts with Series S and frame generation off, and leaves other rendering choices to the revision and supplied flags. Named custom profiles extend a built-in. Environment overrides apply in profile, defaults, experiment, then arm order. Quote environment values. Use `reference` for the public multi-zone route or supply a self-contained track TOML without embedded environment overrides. Set `drawable` only to require a specific observed surface size.

The Series X recipe retains a 1472×828 internal render at 2560×1440 output, Balanced MetalFX, virtual 4K UI, hardware rays, a 120 FPS cap, and the warmup and cooldown settings used for local research. Earlier calibration used a fixed ray program list, a 3440×1876 drawable and a specific M5 Pro setup. The old approximately 3% Downtown and 6% 20-second ABBA cutoffs apply only to that configuration. A new plan reports directional results until you supply your own `threshold_percent`. Frame timing and pacing changes remain visible regardless of the cutoff.

## Operate and inspect

| Command | Purpose |
| --- | --- |
| `status [--watch]` | Inspect the queue or follow it without writing state |
| `report` | Rebuild Markdown summaries and JSON evidence |
| `resume` | Continue pending work after interruption |
| `retry EXPERIMENT` | Re-run one experiment from its locked inputs, or replan a skipped revision |
| `recover EXPERIMENT --check` | Audit the journal and retained preparation for a stopped GPU failure |
| `recover EXPERIMENT` | Verify teardown, run the GPU recovery gate, and restart the sequence if healthy |
| `clean --dry-run [--verbose]` | Estimate the total allocated size cleanup would remove. Add `--verbose` for individual resources |
| `clean` | Apply cleanup policy while preserving raw evidence |
| `results remove QUEUE_ID` | Remove generated reports and raw evidence for one saved queue |

Add `--queue QUEUE_ID` before the command to select a saved queue. Each queue has `plan.lock.json`, `summary.md`, per-experiment reports, `results.json` and a `raw/` directory. Raw logs, plans and JSON evidence can expose local paths and workload data. Review any excerpts before sharing them.

Preparation copies title data into each arm's workspace. Separate shader caches keep baseline and candidate writes isolated. A compatible build can be reused across recognized runtime-only flag changes. Baseline offline prewarm is saved separately after the pinned runner reports success and its shader counters validate. An offline snapshot restores the shader cache and still requires live warmup. A live-ready snapshot also requires matching workload, activation, and pipeline readiness evidence. Both snapshot stages are read-only and each experiment runs against a private writable cache. A failed live pass leaves any earlier verified snapshots available.

Cache seeds import a unified benchmark cache, strip warm markers and require each destination to pass readiness checks. Use `seed list`, `seed inspect ID`, `seed create --help` and `seed remove ID --dry-run` to inspect and manage snapshots. APFS space savings depend on shared blocks. Cleanup output reports logical sizes, allocation estimates and observed free-space changes.

Add `--seeds` to include unused saved cache seeds in queue cleanup. Use `clean --seeds --dry-run --verbose` to see which seeds would be removed and which queues protect the rest. Add `-f` (or `--force`) to include protected seeds. Removing a protected seed can prevent an existing queue from resuming or retrying.

Use `results remove QUEUE_ID` for one saved queue, or add `--results` to `clean` to remove results across all eligible saved queues in addition to regular cleanup. Both commands accept `--dry-run` and `--verbose`. Results include the generated Markdown reports, `results.json`, and the `raw/` evidence. The locked plan and queue journal are retained, so `status` still works and `report` can regenerate reports from the journal. Queues with pending, interrupted, failed, or otherwise retryable jobs are protected by default. Use `-f` (or `--force`) to remove protected results and accept the loss of evidence needed for recovery or diagnosis.

Recoverable failures leave diagnostic evidence and allow healthy experiments to proceed. An interrupted or rejected measurement restarts from A1. The CLI can reuse preparation only after verifying its inputs and checksums. An unresolved fault, ambiguous teardown or changed environment stops execution. Close other Wine sessions before running. Use a fresh state directory for this version and archive any earlier state separately with its raw results.

Recognized Metal and GPU execution errors can enter recovery during prewarm, live preparation, or measurement. Recovery verifies teardown, applies the configured cooldown, and requires a successful Wine/Metal readback and kernel log check. The default budget allows one retry per experiment. If a second failure clears the health gate, the queue moves on and reports the failed arm. An A failure leaves the candidate unevaluated. Later compatible experiments can reuse verified builds and any validated baseline snapshot. An incomplete baseline warmup cannot supply a shared snapshot.

For a queue stopped by a GPU failure before a CLI update, use `recover EXPERIMENT --check --accept-cli-update` to audit the retained checkpoint and locked inputs without gameplay. Remove `--check` to authorize the installed CLI hashes in the queue journal and run recovery. Other locked inputs must still match, and the original plan stays immutable.

## Limitations and validation

This is one-host screening, with no claim of statistical significance or broad gameplay compatibility. Compare identical workloads and inspect activation, visual output, frame pacing and stability separately. The pinned runner's telemetry format and the selected WinMac revision's scripts must match the expected runtime contract. Track-dependent tests do not establish sensitivity on other routes. Mocked tests exercise the queue without running the game.

To verify a checkout, install the package in a fresh environment and run `.venv/bin/python -m unittest discover -s tests -v`. Packaging tests require uv. The installed-workflow tests provide synthetic external benchmark DLLs and check that the CLI rejects missing preparation evidence. The original CLI is [MIT licensed](LICENSE). The separate WinMac-derived subprocess helpers ship under GPL-3.0-or-later. See [third-party sources and license scope](THIRD_PARTY.md).
