# Publishing WinMac benchmark results

Publish benchmark findings as comments on their corresponding upstream GitHub pull requests in `sahib453/WinMac`.

## Review results

For each requested PR:

- Read `pr-{number}-results.md`, `results.json`, `plan.lock.json`, and relevant diagnostic logs.
- Read the upstream PR description, current revision, relevant code changes and existing discussion.
- Verify the tested revisions, dependencies, effective settings and feature activation evidence.
- Verify measurement validity against the benchmark's acceptance criteria and check whether the locked plan includes a screening threshold.
- Check whether the PR has changed since testing. Clearly identify the tested commit if it differs from the current head.

Do not rerun benchmarks unless explicitly requested.

## Interpret results

Distinguish between:

- Measurable performance improvement.
- Measurable performance regression.
- No measurable difference.
- Stability failure.
- Inconclusive or invalid experiment.

Treat a valid comparison without a screening threshold as directional and the FPS verdict as inconclusive. When the plan supplies a threshold, results below it do not establish a measurable FPS improvement or regression.

Distinguish end-to-end performance from isolated CPU or GPU improvements. Do not conclude that an optimization is ineffective merely because it produces no measurable FPS improvement.

Report GPU resets, crashes, retries and other relevant stability findings, including whether they occurred on the baseline or candidate.

Do not claim visual correctness or feature activation beyond the available evidence.

## Comment format

Write concise, technically useful English comments containing:

1. A short conclusion.
2. Hardware, macOS version, execution backend and relevant graphics settings.
3. Baseline and candidate commit hashes.
4. Measurement methodology, including scene, duration, ABBA order and the screening threshold if supplied.
5. Individual run results.
6. Aggregate performance comparison, including FPS, frame time, GPU time and relevant pacing metrics.
7. Relevant stability findings and limitations.

Include additional metrics when they help evaluate the specific optimization. Avoid dumping unrelated counters or large raw logs.

For incomplete experiments, publish stability findings only. Never produce a performance verdict from an incomplete ABBA sequence.

## Privacy and presentation

- Refer to the game generically as "the title" or "the workload".
- Do not disclose personal information, usernames from local paths, absolute filesystem paths, tokens, game files, saves or proprietary assets.
- Do not attach unreviewed logs or configuration files.
- Do not mention private benchmark infrastructure or internal tool names unnecessarily.
- Present results as independent measurements, not as an authoritative review or merge recommendation.
- Avoid generic AI-generated filler, excessive headings and unnecessary explanations.

## Queue processing and publication policy

Enumerate every experiment in the queue, including completed, failed, unstable, skipped, inconclusive and interrupted experiments.

Evaluate each experiment independently:

- **Completed with valid measurements:** publish the performance results.
- **Completed after recovery:** publish valid performance results and disclose previous stability failures.
- **Failed due to a game crash or GPU reset:** publish a stability report if there is sufficient diagnostic evidence. Distinguish baseline failures from candidate failures.
- **Build failure:** publish only if the failure is attributable to the PR rather than the local environment.
- **Failed readiness or activation checks:** report an inconclusive result only if it provides useful information to the PR author.
- **Infrastructure failure, environmental failure, unresolved revision or interrupted execution:** do not publish.
- **Pending experiment:** skip.

Failure of one experiment must not prevent publication of other experiments.

If multiple attempts exist, use the latest valid complete measurement sequence for performance conclusions and include relevant failures from previous attempts as separate stability evidence. Never cherry-pick successful measurements or combine incomplete attempts.

Before publication, check for duplicate reports in the PR discussion.

Return a final summary listing every experiment, its outcome, publication decision, comment URL if published, and the reason if skipped.

## Input

The user will provide a benchmark queue directory, optionally restricted to a comma-separated list of PR numbers. If no PR list is supplied, review all experiments in that queue.
