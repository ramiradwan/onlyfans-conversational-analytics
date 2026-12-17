# Publish a staged generation without copying its graph

`build_candidate` returns a small stored reference for staged SQLite generations. `publish_candidate` verifies it and activates the complete generation without returning graph objects to the scheduler. The reference does not grant authority or replace validation of the stored data.

## Artifact access

`PipelineRun.artifact` explicitly reads the referenced artifact when the result is deferred. It checks the exact generation, source identity, digests, and expiry. It never substitutes the latest generation. Changed source data, expiry, discard, retirement, or a missing generation prevents that read.

The direct `project_account` and rebuild helpers materialize the staged artifact before publication, preserving their snapshot behavior even when sources change immediately afterward. A forced rebuild retains one checked current projection and skips only the graph-revision read used by the unchanged no-op path. It does not skip staging or publication validation. Memory stores and projection catalogs without query metadata use inline artifacts.

The deferred result contains a reference and a reader callback, not cached message or graph objects. Requesting its artifact is account-sized work. Callers that need only publication success should not request the artifact.

## Verification and encoding

Built-in SQLite generations stage typed facts. Candidate hashing and independent verification bind the logical graph, the selected facts, projection digests, ownership, counts, and endpoint closure. An unchanged live receipt can carry the staging check into activation. Without a valid receipt, activation repeats verification.

Caller-owned graphs use ordered row verification and generation-scoped endpoint checks. Inline documents use strict verification and the earliest verified source time. An explicit full read constructs the complete projection or graph. Question preparation verifies without materializing either result, observes cancellation, and checks the live publication after verification.

## Qualification

Run the focused tests and the [full analytics baseline](qualification.md):

```powershell
python -m pytest tests/test_projection_verification.py tests/test_graph_row_encoding.py tests/test_bounded_publication.py tests/test_generation_throughput.py tests/test_graph_digest_stream.py tests/test_analysis_facts.py
python tools/qualify_analytics_baseline.py --output $env:ANALYTICS_EVIDENCE_DIR/bounded-publication-baseline
python tools/qualify_continuous_analytics.py --messages 10000 --query-samples 100 --output $env:ANALYTICS_EVIDENCE_DIR/bounded-publication-workload
```

The workload reports candidate construction and publication before requesting an artifact. It records artifact materialization separately and compares that artifact with a clean rebuild. Cold and forced unchanged phases do not request unused artifacts. The publication peak and final diagnostic-process peak are distinct measurements.

Report private and working-set memory under an explicit guard for capacity tests. An incomplete workload does not establish supported capacity. Passing these tests does not qualify constrained laptops, the complete ingestion-to-interface journey, or production message classification.

Capacity runs can use `--verification-mode digests` to compare newly rebuilt projection, graph, and source digests with the verified stored reference. That reference rebuild reads canonical input and reruns every analyzer, metric and projector without stored-result reuse, using the independent full-object projection. Full mode retains the separate full-object comparison. The selected comparison mode and reference representation are recorded. Warm queries run before the independent rebuild, so that diagnostic computation does not consume the source-cache lifetime before query measurement.

## Live validation receipts

[ADR 0036](../adr/0036-validated-generation-receipts.md) defines the single-use receipt. The exact trigger contract, store identity, schema cookie, monotonic content epoch and generation fields must match inside the activation write transaction. Receipts expire after 60 seconds and are bounded to eight. A missing or invalid receipt requires full validation. Explicit reads and backups retain their complete checks.

A referenced read rejects a mismatched live canonical revision before scanning content. A matching revision is not sufficient: exact canonical identity, stored content, generation bindings and final checks still apply. Missing revision support keeps the full read path.
