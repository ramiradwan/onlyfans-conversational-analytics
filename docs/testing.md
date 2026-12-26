<!-- CODE-VERIFY: Verify local commands, toolchain versions, CI jobs, qualification commands, and workflow links against package scripts and GitHub Actions before editing. -->

# Test changes

Run the backend lane that covers the changed code. The same Python runner selects tests locally and in CI. Bare `python -m pytest` keeps its existing broad default selection.

## Common local checks

Install the dependencies described in [Contributing](../CONTRIBUTING.md). Build the frontend and extension before collecting the whole backend suite; test imports use the generated assets.

| Task | Command |
| --- | --- |
| Fast backend tests | `python tools/test_backend.py fast` |
| Changed test | `python -m pytest tests/test_reply_source_selection.py -vv` |
| All backend integration tests | `python tools/test_backend.py integration` |
| One integration shard | `python tools/test_backend.py integration --shard 2` |
| One exhaustive Windows v9 shard | `python tools/test_backend.py windows-full-regression --windows-v9-group full-1 --workers 4` |
| Full serial Windows default suite | `python tools/test_backend.py windows-full-regression` |
| Inspect an exhaustive Windows v9 shard | `python tools/test_backend.py list windows-full-regression --windows-v9-group full-1` |
| Inspect a lane | `python tools/test_backend.py list integration --shard 2` |
| Validate all classifications and selectors | `python tools/test_backend.py list all --validate` |
| One stateful profile | `python tools/test_backend.py stateful --profile analytics_convergence_fast` |
| Windows platform contract | `python tools/test_backend.py windows-platform` |
| One Windows v9 platform group | `python tools/test_backend.py windows-full-regression --windows-v9-group platform-1 --workers 4` |
| Windows analytics contract | `python tools/test_backend.py windows-analytics` |
| One Windows v9 analytics group | `python tools/test_backend.py windows-full-regression --windows-v9-group analytics-1 --workers 4` |
| One scale qualification file | `python tools/test_backend.py scale -- tests/test_question_identity_scale.py` |

Arguments after `--` pass through to pytest. For example, `python tools/test_backend.py integration --shard 2 -- -k publication -vv` runs a filtered subset. The runner prints the command and writes reports under `artifacts/ci-tests/`. Profile variables apply only to the child process. `fast` runs the fast tier; CI also runs the named stateful profiles as separate steps in its backend-fast job. That job has a 30-minute limit covering the fast selection and all follow-up checks.

## Parallel local backend selection

Install `requirements-dev.txt`, then run `python tools/test_backend_parallel.py --workers 8 --work-dir C:\test-work\backend-1` from the checkout with its test interpreter. Use a fresh work directory on each run. Build the frontend and extension first, as for full serial collection. The runner uses the pinned pytest-xdist dependency. The default worker count leaves one logical core free.

The selection is `not slow and not windows_production and not stateful_tier_a and not stateful_tier_b and not stateful_agent_tier_a`. It also excludes the packaged-runtime and packaging-smoke files and the launcher provisioning loopback test used by hosted runtime qualification. The runner distributes individual tests by default. Use `--dist worksteal` to compare larger queues that rebalance pending work, or `--dist loadfile` to keep every file in one worker when checking fixture behavior. Every selected `serial` test runs in one final process after all workers exit. This barrier applies to this invocation, so schedule other local test jobs separately when they use machine resources.

Windows CI lanes and Linux integration warm a shared Python bytecode cache under the lane's temporary directory on runner storage. Four collection-only pytest processes divide the files before the regular worker pass. Pytest sets Python's cache prefix when collection starts, after startup can read the installed bytecode. The cache includes ordinary and assertion-rewritten bytecode. Both execution phases still collect the full inventory. A work directory inside the checkout does not enable this cache. The serial phase only starts when the parallel report defers tests.

Each process receives its own basetemp, TEMP, TMP and TCP port range. The `unused_tcp_port` and `unused_tcp_port_factory` fixtures use that range. Direct socket binds to port zero retain operating system allocation. The runner sets `tmp_path_retention_policy=failed` and `faulthandler_timeout=300`, verifies collection and execution coverage, and retains each process's log and CI evidence. `junit.xml` merges the original suites, including subtests and setup or teardown errors. `summary.json` records elapsed time, counts and comparison differences. Test failures produce a nonzero exit status.

Add `--baseline-junit C:\test-work\serial\junit.xml` to compare outcomes by node ID with a prior serial or merged report. New tests appear as additional nodes in the comparison. Keep enough free disk space for failed-test temporary files, then remove the work directory after retaining the required evidence.

Windows contract execution requires Windows and the fixed SQLCipher runtime. A Linux collection that skips a Windows-native test does not reproduce that test. Required hosted and packaged-runtime evidence still comes from their respective workflows.

The production layout runs six Windows platform groups, two Windows analytics groups and eight exhaustive complement groups under `sharded-v11-pr-cutover`. Whole files stay together within each population. The independent raw collection, production boot, persistence profiles and CPython 3.13 socket-loop checks run in `windows-qualification`. Linux integration keeps four shards. The [production Windows manifest](../ci/windows-v9-test-shards.json) is shared by local execution and the production gate. The older `--shard` Windows commands and `ci/windows-full-test-shards.json` are historical v8 controls, not the production allocation.

The fast, integration, Windows platform, Windows analytics and exhaustive Windows lanes run with four pytest-xdist workers, set by `CI_PYTEST_WORKERS` or `--workers`. Each worker receives the same per-process isolation as the local parallel runner. Selected `serial` tests then run in one process after the workers exit. The runner merges both phases into one `report.json` and `junit.xml` with the lane's complete collection, so Required CI validates the same evidence as a single-process run. Stateful profiles, explicit selectors and scale qualification run in one process.

The parallel phase uses the pytest-xdist `load` scheduler unless `CI_PYTEST_DIST` or `--dist` selects `worksteal`. The lane report's `execution` section records the scheduler and, for each worker, its test count, busy seconds and idle tail. Each Windows backend job logs its processor, memory and Defender state, and samples processor, disk and memory counters every five seconds during its lane into `host-counters.csv` in the lane artifact.

The `bench/windows-backend/s<shard>-w<workers>-<scheduler>` workflow is a historical v8 worker-count control (three shards). Its results do not qualify v9. Use a manual Product CI run and its complete execution reports for production v9 measurements.

Backend and browser CI jobs use `npm run build:assets --prefix frontend` to generate and compile the same frontend assets without repeating lint and typecheck. The mandatory web job and the normal `npm run build` command retain both checks.

The MSIX producer contract also requires the Windows SDK `10.0.26100.0` tools and UAP v17 schema. Install the SDK before running `tests/test_msix_packaging.py` or the Windows platform/full regression lanes. A missing SDK on Windows fails qualification instead of skipping it. See [MSIX packaging](../packaging/msix/README.md) for isolated profiles and the remaining installed-system gates.

Other local checks:

```powershell
python -m pytest
lint-imports
npm run check:architecture --prefix frontend
npm run check:architecture --prefix extension
npm test --prefix frontend
npm test --prefix extension
npm run build --prefix frontend
npm run build --prefix extension
npm run audit --prefix extension
```

## Keep tests independent of the date

A test gives the same result on every date and at every time of day. This applies to every test suite, its fixtures and the qualification tools.

- Code that needs the current time takes it as an argument, or takes a clock argument. The system clock may be the default.
- A test passes its own time or clock, or derives every instant in its data from the clock the code under test reads. `datetime.now(timezone.utc) - timedelta(days=1)` is such an instant. A fixed calendar date is safe only when no code in the test reads the system clock.
- A checked-in fixture with a fixed instant is used with a clock the test controls. Otherwise the test replaces the instant with one derived from the system clock.
- Product SQL takes time as a parameter. It does not read SQLite's clock through the time value `'now'`, a date function without a time value or `CURRENT_TIMESTAMP`. One migration stamps the rows it cancels that way, and `tests/test_clock_ahead.py` lists it as the only exception.

`CI_CLOCK_AHEAD_DAYS` moves the wall clock of a backend test run ahead by that many days. The pytest process, its workers and the Python child processes that inherit its environment read the moved clock. Such a run is a detection check. A test that passes without the variable and fails with it most often depends on the date. It can also be a test that compares the moved clock with one that stays real, such as a file time.

`CI_CLOCK_AHEAD_MIN_DAYS` makes a run fail unless each of its pytest processes measures its clock at least that many days ahead of a real clock. Only the test tooling reads the two variables. Code under `app/` neither reads them nor imports the clock library.

| Task | Command |
| --- | --- |
| One lane with the clock 400 days ahead | `python tools/test_backend.py fast --clock-ahead-days 400` |
| One test with the clock 400 days ahead (PowerShell) | `$env:CI_CLOCK_AHEAD_DAYS = "400"; python -m pytest tests/test_clock_ahead.py` |

The [Clock ahead workflow](../.github/workflows/clock-ahead.yml) runs the fast lane and the four integration shards with the clock 400 days ahead on pull requests to main, on pushes to main, once a day and on request. It sets the minimum to one day, so a lane that lost its moved clock fails. The daily run keeps the tested date moving with the calendar. A scheduled run can start late or be skipped, and one run a day samples one time of day.

The moved clock is Python's wall clock. Monotonic clocks, SQLite's own clock, file times, native code, other programs, Node and browsers keep the real time. So does a value that a module read from the clock before the test process moved it. So does a Python child process started with `-I`, `-E` or `-S`, with an environment that drops `PYTHONPATH`, or with another `sitecustomize` module earlier on its path. The frontend, extension, native and browser suites do not run with a moved clock. The workflow runs on Linux, so a test that runs only on Windows meets the moved clock only when a developer runs it that way.

## Protected architecture-impact gate

The pull-request gate classifies changed paths from the architecture manifest. Mapped invariants require an `affected` or `not affected` disposition. Affected invariants, enforced rules, authority relationships, and exceptions also require a rationale, named boundary, and safety evidence.

```powershell
python tools/check_boundary_declaration.py --base-ref origin/main --head-ref HEAD --pr-body-file .github/pull_request_template.md
python tools/check_boundary_declaration.py --changed-file frontend/src/components/ConversationCard.tsx --report-only
```

The first command validates a local pull-request body and diff. The second only reports path classification. [The standalone architecture workflow](../.github/workflows/architecture-impact.yml) handles pull-request body edits without rerunning the full CI workflow.

## Stateful ingestion tests

The Brain suite compares `HistoryRepository` with an independent state model. It covers repository transitions D01-D09, A01-A14, N01-N12, and N14-N20. Transport transitions S01-S03 and parser transition N13 have separate tests.

```powershell
python -m pytest tests/state_models/test_brain_ingestion_model_independence.py
python -m pytest tests/hardening/falsifiers/test_falsifiers.py
python -m pytest tests/stateful/test_brain_ingestion.py
$env:HYPOTHESIS_PROFILE="tier_a_general"; python -m pytest --override-ini=addopts= tests/stateful/test_brain_ingestion.py::TestBrainIngestionGeneral
$env:HYPOTHESIS_PROFILE="tier_a_deletion"; python -m pytest --override-ini=addopts= tests/stateful/test_brain_ingestion.py::TestBrainIngestionDeletion
```

The CI profiles run 15 general and 10 deletion histories. Use `dev` for a smaller local run and `--hypothesis-seed=<seed>` to replay a failure.

## Persistent ingestion tests

These tests reopen `HistoryRepository` over the same encrypted SQLite file and verify replay, staging, deletion barriers, and recovery.

```powershell
python -m pytest --basetemp .test-tmp-tier-b tests/stateful/test_brain_persistent_ingestion.py
$env:HYPOTHESIS_PROFILE="tier_b_general"; python -m pytest --basetemp .test-tmp-tier-b-general --override-ini=addopts= tests/stateful/test_brain_persistent_ingestion.py::TestPersistentGeneral
$env:HYPOTHESIS_PROFILE="tier_b_deletion"; python -m pytest --basetemp .test-tmp-tier-b-deletion --override-ini=addopts= tests/stateful/test_brain_persistent_ingestion.py::TestPersistentDeletion
$env:HYPOTHESIS_PROFILE="windows_persistence_smoke"; python -m pytest --basetemp .test-tmp-tier-b-smoke --override-ini=addopts= tests/stateful/test_brain_persistent_ingestion.py::TestWindowsProductionPersistenceSmoke
python tools/qualify_persistent_ingestion.py --output docs/architecture/persistent-ingestion-local-evidence.json
```

Windows CI builds and probes the pinned SQLCipher wheel. The release workflow also probes the frozen executable. Checked-in local evidence verifies persistence semantics but is not packaged-runtime evidence.

The normal wheel producer restores only an input-matched, attested cache, otherwise it builds from the fixed sources. For an explicit cold qualification, dispatch `gh workflow run ci.yml --ref <candidate-branch> -f force_sqlcipher_cold=true`. Both the wheel and native dependency cache restores are disabled; all mandatory tests still run. The separate SQLCipher cache publication workflow has attestation privileges only for a successful exact-source protected-main CI push. It checks the newest actual producer and every staged byte before signing; a reused wheel is not republished. A publication failure does not invalidate CI or permit unchecked reuse.

Post-merge acceptance: record the successful main-push CI and publication run, confirm attestation and cache save succeeded, then dispatch ordinary CI with the same build inputs and verify the cache restore and verification steps succeeded and the build step skipped. Record the cold and warm timings, input fingerprint, source revision and run IDs. If the runner image changes or the attestation fails, the build must take the cold path; a cache miss is not qualification of reuse.

## Deterministic analytics rebuilds

This suite rebuilds one canonical state twice under a frozen `ReproducibilityContext`. The oracle compares semantic output, provenance, identities, graph content, digests, and referential closure.

```powershell
$env:HYPOTHESIS_PROFILE="analytics_determinism_fast"; python -m pytest --override-ini=addopts= tests/stateful/test_analytics_determinism.py::TestAnalyticsDeterminism
python -m pytest --override-ini=addopts= tests/stateful/test_analytics_determinism.py
```

The CI profile runs 30 generated canonical states. Incremental convergence and persistent storage have separate suites.

## Agent delivery tests

The Agent suite drives `DurableIngestOutbox` and encrypted IndexedDB through a persistent Node harness. It compares each transition with the Python delivery model.

```powershell
$env:HYPOTHESIS_PROFILE="agent_tier_a_general"; python -m pytest --override-ini=addopts= tests/stateful/test_agent_delivery.py::TestAgentDeliveryGeneral
$env:HYPOTHESIS_PROFILE="agent_tier_a_deletion"; python -m pytest --override-ini=addopts= tests/stateful/test_agent_delivery.py::TestAgentDeliveryDeletion
python tools/qualify_agent_delivery.py
```

The CI profiles run 5 × 10 general and 4 × 10 deletion histories. [Local evidence](architecture/agent-delivery-local-evidence.json) records executed transitions, versions, timings, and the failing falsifier probe.

## Analytics convergence tests

These tests commit synthetic frames through `HistoryRepository`, update the live analytics pipeline, and compare active output with a clean rebuild. The oracle checks complete semantic content, provenance, graph closure, publication freshness, and deletion closure.

```powershell
$env:HYPOTHESIS_PROFILE="analytics_convergence_fast"; python -m pytest --override-ini=addopts= tests/stateful/test_analytics_equivalence.py::TestAnalyticsConvergence --hypothesis-show-statistics
$env:HYPOTHESIS_PROFILE="analytics_deletion_fast"; python -m pytest --override-ini=addopts= tests/stateful/test_analytics_equivalence.py::TestAnalyticsDeletionConvergence --hypothesis-show-statistics
python -m pytest --override-ini=addopts= tests/stateful/test_analytics_equivalence.py::test_analytics_convergence_falsifiers_reject_metric_provenance_identity_graph_and_deletion_faults
python tools/qualify_analytics_convergence.py --output docs/architecture/analytics-convergence-local-evidence.json
```

CI runs six general histories of fourteen deliveries and four deletion histories of eleven deliveries. Stress profiles provide broader local runs. [Local evidence](architecture/analytics-convergence-local-evidence.json) records executed operations, restarts, rebuilds, timings, versions, and expected failures.

## CI coverage

GitHub Actions uses Python 3.11 and Node.js 22. [Product CI](../.github/workflows/ci.yml) runs fast backend checks, four isolated integration shards, Windows platform and analytics contracts, browser acceptance, and frontend/extension checks. Existing stateful profiles remain required. Every Windows consumer verifies the shared SQLCipher artifact's source and workflow run.

The web job starts independently and installs only JavaScript dependencies. It retains frontend and extension tests, architecture checks, the production builds and their existing lint/typecheck, generated-theme checks, provisioning module tests, analytics conformance, build audits and snapshot qualification. Documentation validation and architecture manifest/declaration run in mandatory preflight; Python import contracts remain required in backend-fast. A backend setup failure therefore does not prevent the web job from reporting its own results.

CI, clock-ahead and visual-capture installs use the lockfiles and skip npm audit and funding requests. Backend CI restores the companion wheel using an exact key for the crate sources, pinned build tools, operating system and Python runtime. It checks the source key and wheel digest before installation and builds the pinned crate on a miss. Only protected main pushes can publish the wheel cache. The existing fixed SQLCipher wheel still supplies Windows dependencies.

After the fast backend tests, four subprocess slots run the eight required profiles and falsifiers. Each subprocess keeps its own selectors, environment, temporary files and evidence. A failed subprocess fails the step after all results are retained.

Browser acceptance runs on two Windows runners, `browser-e2e-core` and `browser-e2e-catchup`, with at most two active matrix jobs and one Playwright worker each. Every runner builds its own qualification assets. The checked-in browser registry assigns whole files; the runner compares that registry with an independent, unfiltered Playwright collection before executing a lane. The stable `windows-browser-e2e` check requires both lanes and the reporting-safety job, validates complete execution and source/run/producer provenance, and only then assembles the existing Legal evidence bundle. It remains a dependency of Required CI. The backend and full Windows requirements are unchanged.

The reporting-safety job exercises the actual pinned Playwright reporter with synthetic failures, retries, skips and interruptions, the existing JavaScript diagnostic redaction tests, and `tools/e2e-capture/tests/test_session_diagnostics.py` explicitly. That Python file is outside the ordinary backend `testpaths`; it must not rely on incidental discovery. See the [browser harness guide](../tools/e2e-capture/README.md) for the matching local commands.

Provisioning restart/resume controller checks have a different owner: `tests/test_provisioning_resume_browser_module.py` invokes `node --test app/provisioning/provisioning-resume.test.mjs` during backend tests. That Node module does not import browser dependencies. Browser finalization checks remain in the separate visual suite. Moving checks between these layers requires preserving their explicit invocation and dependency setup.

Main pushes and manual runs also require analytics scale qualification on Windows: long-idle lifecycle checks, the 100,000-record identity case, large graph reads, and SQLite crash/lease boundaries. Packaged-runtime and TPM qualification keep their separate artifact and hardware prerequisites. Product CI has no duplicate nightly schedule; other scheduled qualification workflows retain their own triggers.

The Required CI gate validates job results and executed coverage. The older build-and-test and windows-tests check names forward its result during branch-rule migration. Architecture impact remains independently required. Pull requests require the complete Linux default suite, focused Windows platform and analytics contracts, existing stateful profiles, and browser acceptance. Exhaustive Windows execution is required on every main push and manual run.

The exhaustive Windows complement runs in eight isolated jobs, `windows-full-regression-1` to `windows-full-regression-8`. The stable `windows-full-regression` aggregate accepts a skipped producer only on pull requests and requires successful producers on main and manual runs. Required CI independently validates the newest execution of each producer against the raw default inventory, six platform groups and two analytics groups. Only the eight reviewed skip identities intentionally overlap. Missing files, overlapping ownership, incomplete execution, mismatched source/run/attempt evidence and uncorroborated skips fail the gate.

Every pull request still collects the independent raw Windows inventory and proves each default case executes in Linux or its required Windows contract. A Linux skip cannot replace required Windows execution. The gate's closed cutover baseline permits only fourteen reviewed test identities with their exact execution platform and skip reason. Windows exceptions stay in their reviewed focused contract lane, and the four Linux process-filesystem cases must execute on Linux. Windows production boot requires actual execution of every selected case. New identities, changed reasons and skipped explicit profiles fail closed. Exhaustive main/manual runs retain same-run skip corroboration.

The Windows qualification job validates the production v9 manifest immediately after its
complete raw collection, including on pull requests. Required CI independently
compares that same raw inventory with the manifest even when exhaustive execution
is skipped. Added, removed or reclassified default files therefore fail before
merge. Run `python tools/test_backend.py validate-windows-v9-manifest --inventory <raw-Windows-report.json>`
to repeat the check without recollecting or executing the tests. This inventory
check does not qualify exhaustive execution; every shard must actually pass for
main/manual qualification.

## Add or classify a backend test

Tests inherit their module's `pytestmark = pytest.mark.ci_tier("fast")` declaration. Use `integration` for database, pipeline, projection and graph lifecycle behavior. A test-level declaration overrides a module default; conflicting declarations at one scope are errors. Keep large-data correctness cases required. `scale` does not authorize removing a previously required test.

New tests in an existing integration file inherit that file's shard. For a new integration file, declare its tier and run `python tools/test_backend.py update-manifest`, then inspect the diff. Existing shard assignments stay unchanged. Add `windows_compat` when native behavior requires Windows execution and give it a reviewed Windows contract selector. `serial` describes tests that must not run concurrently on one runner.

For fixtures that start from the same current SQLite schema, build the schema once per module in each worker and copy it to each test's temporary directory. Reopen each copy with the normal store constructors. Keep fresh and historical schema setup in tests that exercise migrations.

New default tests in an existing file also inherit its exhaustive Windows shard. When adding a file, collect the raw inventory with `python tools/test_backend.py list windows-full-regression --output-dir artifacts/windows-inventory`, then run `python tools/test_backend.py update-windows-v9-manifest --inventory artifacts/windows-inventory/report.json --dry-run`. Review the proposed addition and repeat without `--dry-run` to save it. This preserves existing assignments and records additions/removals. New files are allocated by selected node count until measured. The raw collection remains available even when a new file has no shard assignment or analytics classification.

Run `python tools/test_backend.py list all --validate` before submitting classification changes. Unclassified tests, missing assignments, stale selectors and overlaps produce actionable errors. Bare pytest remains available and keeps its previous marker exclusions.

## Diagnose or rerun CI

Open the failed job's summary first. It reports the failing node ID, phase, platform, profile and reproduction command. Detailed phase reports, JUnit and timing data are retained as artifacts for 14 days. Stateful failure output retains Hypothesis replay information when emitted.

If a job stops before its final summary, check the last `[ci-progress] start` line in the Windows job log and the artifact's `progress.jsonl`. The journal records collection, test phases and outcomes as they happen. Windows execution also prints a traceback after a test spends two minutes running; that diagnostic does not terminate the test or make a later pass a failure. Packaging smoke tests retain separate `packaging-smoke-*.jsonl` files with the last installer, listener and cleanup stage. Partial progress is diagnostic evidence; the gate still requires a complete final test report.

Subtests keep their own outcomes and sequence within the parent test. A passing parent cannot hide a failed or skipped child.

Use GitHub's **Re-run failed jobs** or **Re-run job** controls to retry the affected jobs. Successful jobs from earlier attempts of the same source and workflow run remain usable; a newer failure cannot be replaced by an older success. If required evidence has expired, start a fresh complete run. Tests are not automatically retried until green.

For browser failures, open the failing lane and its `browser-e2e-diagnostics-<lane>-<source>-<run>-<attempt>` artifact. This contains only validated, restricted metadata; malformed or missing reports produce a bounded diagnostic code. It does not upload arbitrary failed console output, error text, screenshots, traces or video. Complete `browser-e2e-inputs-...` artifacts are immutable and publish only after the producer evidence passes validation. The aggregate keeps their directories separate and selects evidence from each job's newest actual producer attempt; it cannot substitute an older pass for a newer failure. The stable `legal-activation-v2-<source>` artifact is replaced only after the complete aggregate succeeds.

Playwright's existing CI retry setting remains in force, and catch-up tests retain their existing zero-retry override. Browser reports distinguish a first-attempt pass from a retry pass; the backend paragraph above does not change this browser policy. For a focused local reproduction, use the ordinary Playwright command and the failed file or test title from the registry. A targeted run is diagnostic and cannot satisfy complete lane coverage.

For browser rollout comparisons, dispatch the existing [Product CI workflow](../.github/workflows/ci.yml) with both `browser_qualification` and `browser_serial_control` enabled. One run then executes the complete serial control alongside core/catch-up at the same source revision. Requesting serial control without qualification fails the safety job. The stable browser aggregate requires the requested control's newest successful evidence and exact inventory/outcome parity before producing the Legal bundle. Ordinary PR and main runs, and manual runs without that opt-in, skip this additional control while retaining both required browser lanes.

Qualification rejects any observed retry while preserving the underlying retry configuration, all journeys, deadlines and the catch-up negative-observation window. Record three distinct, complete, clean dispatches at the candidate SHA, each containing a serial/split pair, with exact identity/outcome parity, queue and bootstrap time, execution/assembly time, and runner minutes before making a rollout claim. Rerunning the same workflow run does not create a new comparison sample. A green serial control alone is not a paired comparison; these runs establish neither p95 latency nor visual-suite qualification.

After each hosted run finishes, save its metadata as `run.json` and its complete job-attempt history as `jobs.json` in one evidence directory. `python tools/browser_ci_metrics.py artifacts/browser-comparison/pair-1 artifacts/browser-comparison/pair-2 artifacts/browser-comparison/pair-3 --output artifacts/browser-comparison/timings.json` reports prerequisite/queue, bootstrap, execution, assembly and runner-minute measurements from those saved inputs. It reports medians and the slowest observation across samples without claiming qualification. Keep these timing observations alongside the independently validated coverage and outcome evidence.

Start each comparison with `gh workflow run ci.yml --ref <candidate-branch> -f browser_qualification=true -f browser_serial_control=true`. Repeat at the same candidate commit for three distinct runs. Download each run's `browser-e2e-inputs-*` artifacts with `gh run download <run-id> --pattern 'browser-e2e-inputs-*' --dir artifacts/browser-comparison/pair-1`, changing the directory for the other runs. Keep the original artifact directories. Then run `python tools/browser_ci_compare.py --run <run-1> artifacts/browser-comparison/pair-1 --run <run-2> artifacts/browser-comparison/pair-2 --run <run-3> artifacts/browser-comparison/pair-3 --output artifacts/browser-comparison/coverage.json`. This verifier reads fresh GitHub run/job history and the source-versioned registry and policy; it refuses failed jobs, repeated attempts, reused runs, mismatched source, retries, and missing execution outcomes. Saved summaries or a complete bundle alone cannot qualify a comparison.

Integration assignment is checked in. Download complete successful Linux timing artifacts, then run `python tools/test_backend.py update-manifest --rebalance --timings artifacts/ci-evidence --dry-run`. Review the assignments and repeat without `--dry-run` to save them. The importer combines setup, call and teardown times, takes the median across complete samples, and rejects targeted or stateful runs. A file-to-seconds JSON mapping is also accepted. Record the source run, sample count and report digest with each reviewed rebalance. A shard over ten minutes produces a maintenance warning; its thirty-minute timeout protects against runaway execution.

The Windows platform and separate qualification jobs have a 60-minute cap; qualification owns production boot and all three persistence profiles. All profiles and their required evidence remain enabled; the diagnostic traceback timer still does not terminate tests.

To rebalance the production Windows groups, download all sixteen successful partition reports from a single clean run, retaining their original artifact directories, and use the same run's raw `legacy-windows-reference/report.json`:

```powershell
python tools/test_backend.py update-windows-v9-manifest --inventory <raw-report.json> --timings <complete-report-directory> --rebalance --dry-run
```

The importer requires exact source, attempt, raw collection, producer, four-worker execution and complete selection. It weights serial seconds fully and parallel seconds at one quarter. To use timing data from a different allocation, pass that run's manifest with `--timings-manifest`. A v10 sample must include all fifteen groups from its source manifest. Review the proposed assignments and repeat without `--dry-run` to save them. Normal updates preserve existing owners. A measured rebalance can change owners within the current 8/6/2 layout and keeps the coverage and reviewed overlap. A production group command collects the full inventory. Use bare pytest for focused reproduction. Narrow runs never qualify hosted coverage.

The current allocation uses attempt 1 of run 51227216418 as the complete reference. For Windows focused groups and Linux integration, use the larger file weight from run 51160381034 when both runs measured exactly the same cases in that file. Count serial tests at their current weight and apply the local setup ratios only to the affected Windows fixtures. Linux keeps its measured setup durations. New cases in existing files use the measured mean for those files. The new companion-wheel test file uses its local timing. The manifests record the source report digests and the adjustments.

## Roll out the parallel lanes

The telemetry-only [baseline run 36804164704](https://github.com/ramiradwan/onlyfans-conversational-analytics/actions/runs/36804164704) passed at source `14adf8d7160929d141a5e34426bb19f9aafff6b1`, attempt 1, on Python 3.11.16. It retained the original selections. Its four jobs completed successfully in 48m 43s from the first job's start to the final job's completion.

| Baseline catch-all | Pytest wall time | Selected | Passed | Skipped |
| --- | --- | --- | --- | --- |
| Ubuntu | 23m 45s | 4,662 | 4,581 | 81 |
| Windows | 41m 37s | 4,665 | 4,651 | 14 |

The baseline's 131 integration files have complete Ubuntu measurements. The [shard manifest](../ci/backend-test-shards.json) records the source artifact, report digest and one sample per measured file. Those original assignments each contained about 316 seconds of recorded setup, call and teardown time, excluding bootstrap and collection.

The analytics expansion added 32 integration files with provisional assignments and preserved the original 131 assignments. Main integration adds catch-up, companion readiness, configuration restart, origin composition, native ACL and migration-history coverage. Existing assignments remain unchanged. Collect successful hosted timings for the complete current inventory before rebalancing; the older estimates do not describe the expanded suite. The baseline browser job took 12m 28s including its wheel dependency, so integration tests may no longer control the critical path after Windows shadow retirement.

The Windows PR cutover was owner-authorized on 2026-10-08 after three clean source-matched PR/manual pairs passed independent raw evidence review: [36979816565](https://github.com/ramiradwan/onlyfans-conversational-analytics/actions/runs/36979816565) / [36979861591](https://github.com/ramiradwan/onlyfans-conversational-analytics/actions/runs/36979861591), [37138860551](https://github.com/ramiradwan/onlyfans-conversational-analytics/actions/runs/37138860551) / [37138944934](https://github.com/ramiradwan/onlyfans-conversational-analytics/actions/runs/37138944934), and [37150620596](https://github.com/ramiradwan/onlyfans-conversational-analytics/actions/runs/37150620596) / [37150647474](https://github.com/ramiradwan/onlyfans-conversational-analytics/actions/runs/37150647474). Each pair had zero missing required node IDs, successful Windows contracts, complete execution, and unchanged permitted skip reasons. No existing default test may be demoted to optional scale execution.

Retain source-bound comparison receipts outside the product repository. The reviewed raw-audit receipt has SHA-256 `fa230a70cabe1ea85e2ae0904bc41eaacaa26e4f8f5f6f70127f5e102a2160db`. A failed or incomplete pair does not count toward the three required comparisons. This correctness evidence does not establish latency targets. Browser and visual CI changes need their own qualification.

Keep the existing required check names while deploying the new gate. Add Required CI to branch rules only after it has reported successfully on the current revision and open pull requests can produce it. Retire compatibility aliases in a later change; architecture-impact remains independently required. Historical release evidence continues to use the CI policy declared at its source revision.

After retiring the duplicate Windows PR run, measure both runner execution time and push-to-required-result time, including queue and bootstrap delays. Aim for the first actionable result within three to five minutes. The targets are backend p95 at most fifteen minutes and complete required CI p95 at most twenty minutes; publish the sample count with the percentiles. Use the first twenty representative completed PR runs as the initial review window. Three clean shadow comparisons establish correctness, not a credible p95. Also track total runner minutes so faster feedback does not conceal disproportionate cost.

[Visual capture](../.github/workflows/visual-capture.yml) runs separately on every main push and pull-request revision, without workflow path filters. Its stable `visual-capture` job always evaluates the required surface/browser and visual contracts, the three capture groups and any requested serial control. Contracts remain required, and dynamic transitions, frontend captures, freshness transitions, review checks, static surfaces, diagnostic images and color qualification retain their coverage. The matrix starts independently of contracts, with at most three isolated capture runners and four workers per runner; it does not increase the existing 20-minute producer timeout. The optional qualification control uses one additional isolated runner.

Local checks do not count as hosted acceptance. The original visual-v1 rollout used the following three-pair protocol; retain it for full serial-control requalification. Under visual-v2 the case population and required stable check are unchanged, but the dynamic cases are partitioned by view and `dynamic-a` also runs the freshness cases. Use the normal required exact-head runs for rollout evidence and targeted qualification as budget permits. For a full paired comparison, dispatch `gh workflow run visual-capture.yml --ref <candidate-branch> -f visual_qualification=true -f visual_serial_control=true` for three distinct runs at the same candidate commit. Each run compares the full serial capture with the union of dynamic-a, dynamic-b and remaining captures; repeated attempts of one run are not additional samples. The aggregate must independently verify the inventory, complete outcomes, approved output hashes and newest producer provenance before publishing. Add the stable visual check as required only after the hosted qualification and a separate branch-rule review.

Download each run's `visual-inputs-*` artifacts while preserving their original directories, then run `python tools/visual_ci_compare.py --run <run-1> artifacts/visual-comparison/pair-1 --run <run-2> artifacts/visual-comparison/pair-2 --run <run-3> artifacts/visual-comparison/pair-3 --output artifacts/visual-comparison/coverage.json`. The comparator verifies fresh GitHub execution metadata against the source-versioned policy and independently checks each pair; summaries or screenshot counts alone cannot establish coverage. Keep timing measurements separate: report queue/prerequisite waits, dependency bootstrap, capture preparation (including Vite build), scenario execution, assembly and runner minutes. Three clean pairs demonstrate the planned comparison, not p95 latency.

Save each completed run's `run.json` and full `filter=all` job-attempt history as `jobs.json` in its evidence directory. `python tools/visual_ci_metrics.py artifacts/visual-comparison/pair-1 artifacts/visual-comparison/pair-2 artifacts/visual-comparison/pair-3 --output artifacts/visual-comparison/timings.json` summarizes hosted job/step timings, runner minutes, medians and slowest observations. The capture step includes fixture preparation; use the verified producer phase timings to distinguish Vite build from scenario execution. The timing report makes no qualification claim.

For Product CI and visual operations, run `python tools/product_ci_metrics.py <run-directories> --source-graph --output artifacts/ci-timing.json`. Include complete API metadata for all observed runs, not only passes. The report uses a 30-day window ending at the newest supplied run (or `--as-of`), separates exact-source policy, event, outcome and first attempt/rerun, and reports raw median, nearest-rank p95, sample count, first-attempt rates, runner minutes, queue estimates and the source-defined longest dependency path. Fewer than twenty observations or an unknown policy mark p95 provisional. A skipped matrix is collapsed only when GitHub supplies its exact unexpanded administrative skip and no expanded jobs. Unknown first-attempt outcomes and missing dependencies remain unknown. Manual qualification runs are not normal PR or main samples. Hardware-normalized timing remains unavailable without empirically calibrated phase-specific host controls: do not use a single CPU factor for storage, network or dependency work. The report is diagnostic, never a release gate.

For diagnosis, open the group's job summary and `visual-diagnostics-<group>-<source>-<run>-<attempt>` artifact. Only validated restricted metadata or fixed diagnostic codes are retained from failed producers. Complete `visual-inputs-...` artifacts publish only after validation and remain immutable. The gate assembles approved screenshot/report paths, runs the existing color qualification and binds its output before replacing `visual-states-<source>`. See the [visual harness guide](../tools/visual-capture/README.md) for stage commands and shared-workstation constraints.

[Retention Phase-B evidence](../.github/workflows/retention-phase-b-evidence.yml) starts from a successful exact Product CI run instead of polling for one. The supplement remains an explicit workflow.

See [Product qualification](qualification.md) and [Windows acceptance](installation-and-acceptance.md) for release checks.

## Desktop onboarding reliability

Run the desktop setup, enrollment, adapter and continuation tests with the
browser-task admission, coordinator, pairing, activation and WebAuthn tests.
Qualify popup readiness on the authenticated companion channel with
`extension/qualification/companion-production-browser.mjs --readiness-epoch`.
The harness uses a synthetic consent choice and holds replies after they reach
Brain. It exercises Chromium and the production companion modules.

Keep source and installed results separate. For a baseline and candidate
comparison, record the exact Product, extension, Provider and Contracts
coordinates. Use matching hardware and scenario order. Run at least 30 trials
per timing scenario and record p50, p95 and max, request counts and idle CPU.
Measure the time to a current action or readiness indication. Record deliberate
holds and external delays separately, and retain the seed and trace for each
failed schedule.

Use the installed Windows journey before qualifying the refactor. Exercise both
installation orders, both boot roots, restart and upgrade, and recovery after
lost replies or interrupted pairing. Include verification of local passkeys,
account and profile changes, and recovery of the original optional activation.
Record the supported Windows, browser and WebView2 versions with each result.
