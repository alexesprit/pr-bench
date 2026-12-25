# winmac-pr-bench contributor guidance

Read [README.md](README.md) for the installed CLI and prerequisites, [PREPARE.md](PREPARE.md) for experiment preparation, and [THIRD_PARTY.md](THIRD_PARTY.md) before changing or adding third-party code.

## Benchmark contracts

- Prepare explicit, committed baseline and candidate revisions before execution. Keep experiment plans immutable and preserve the hashes that bind plans to their inputs.
- Preserve independent A1 → B1 → B2 → A2 measurements. Build and preparation reuse require compatible, verified artifacts and isolated writable caches.
- Use external WinMac, winmac-bench-macos, and VIrage inputs. The measurement and preparation DLLs are explicit machine configuration inputs. Reject missing or invalid pipeline readiness evidence before measurement.
- Preserve interruption recovery, failure isolation, and the GPU health gate. Keep raw evidence available for reporting and diagnosis.

## Safe development

- Use temporary homes, synthetic repositories, and mocked build and runner processes for development and tests. Get explicit approval before launching the game or running live GPU recovery.
- Keep test writes away from active Wine prefixes, game saves, shared shader caches, and existing benchmark state. Preserve historical results and research artifacts.
- Keep personal paths, private tools, local presets, proprietary binaries, and raw research data out of source, fixtures, and examples. Verify license and attribution requirements before adding third-party material.

## Documentation

- Describe the repository's current behavior, requirements, and workflows. Keep dated run results, past calibration details, incident investigations, and change history with the corresponding research artifacts or Git history. Document version differences when they affect a supported workflow, and identify the versions or state formats involved.

## Commits

- Write commit subjects in the imperative mood. For example, use `Validate pipeline readiness evidence`.

## Validation

- Run `python -m unittest discover -s tests -v` with the package installed in a fresh environment. Packaging tests require uv.
- Run `ruff check .` and `ruff format --check .`. For packaging changes, build the wheel and source distribution with `uv build` and check their contents.
- For changes to the CLI or machine configuration, test the installed entry point from an unrelated working directory with an isolated home. Validate the checked-in examples and exercise the affected workflow with synthetic inputs.
