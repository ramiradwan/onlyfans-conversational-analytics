# Process changed conversations

The production analytics pipeline recomputes changed conversations and reuses unchanged conversation outputs. It then validates and publishes a complete graph and metrics generation. Publication remains complete. The built-in SQLite path also [reuses unchanged selected facts](shared-graph-storage.md).

## Independent findings

A task result can change a report without changing a conversation. The existing scheduler services the affected account. It can recover missed notifications from durable work and periodically reconcile a store after restart. A findings change alone does not start a graph build.

The canonical transaction records the affected scope and advances the change revision. A separate safety revision invalidates unsafe reads even if maintenance stops. The queue tracks execution work independently of report maintenance. The report writer replaces affected rows and records a cut in one analytics transaction. Only then can it acknowledge captured changes. Concurrent replacements remain outstanding. If the store identity changes, the account needs reconstruction.

The browser reads `/api/v1/insights/findings/publication` and uses the returned publication ID for findings, literals, recurring mentions and evidence. The subjects of one fan come from the current publication and name it in the response. A change event only prompts an authenticated read. Until a complete, eligible report is available, the client cannot substitute a graph result or another account's report. See [ADR 0057](../adr/0057-optional-local-nlp-contracts.md) for admission, retention and recovery.

## Source reads and change detection

The canonical gateway streams the exact account digest used by the publication witness. The same pass records a digest for each conversation. It does not assemble a full account message model. Changed conversations are loaded individually, and their contents must match the recorded digest before computation. A supplied database connection remains under its caller's transaction control; the gateway never commits or rolls it back.

The digest covers the conversation metadata, ordered messages, text, direction, timestamps, and source ordinals. Appends, edits, deletions, late arrivals, participant changes, and retention changes therefore cannot silently reuse incompatible output. Account revision alone is not a reuse key.

An unchanged conversation supplies its message enrichments, metrics, and local graph records. A changed conversation uses the [verified analyzer results](enrichment-reuse.md), then rebuilds its metrics and local graph. Analyzers with undeclared inputs rerun. Custom projectors use the caller-owned graph path.

Canonical digest calculation covers source content outside the selected period. [Source verification tokens](read-verification.md) allow bounded reuse of an unchanged identity; cache misses still scan content. Post-commit scheduling reads only the account revision; it does not load message bodies.

A message-local analyzer can reuse prior output whose verified input agrees, even if a deletion or late arrival changes its ordinal. Contextual analyzers recheck the selected context window. Staging and verification hash the complete logical result from the typed values. This work preserves exact publication digests and can take longer on large accounts.

A build starts from the active publication only while its process-local proof still matches the stored content. Erasing findings after a deletion or an expiry leaves the publication unchanged and keeps that proof, so the next build recomputes the affected conversations. Any other tracked change ends this proof. The next build then needs a full check of the publication and reads every conversation again, although it can still reuse matching analyzer results. A conversation that is created again after its deletion is always read again from its canonical rows. See [ADR 0036](../adr/0036-validated-generation-receipts.md).

## Graph assembly and visibility

Shared participants, topics, and entities use their stable identities. Only records supplied by current conversations enter the assembled graph. A conversation with no retained messages loses its predecessor graph membership as well as its metrics. Participant conversation timelines are reconstructed from the current metrics, so deleting a middle conversation reconnects its remaining neighbors without retaining the deleted conversation.

Account aggregates are recalculated from current conversation metrics. Node and edge conflicts fail validation. The full generation retains the existing source-identity, publication-witness, and atomic activation checks. No reader sees updated edges paired with old metrics.

## Recovery and expiry

The default runtime checks canonical accounts every 30 seconds after starting its scheduler. This recovers dropped notifications, failed startup attempts, and expired projections even without a question request or new ingestion. One account's failure does not prevent checking later accounts. Work uses the existing bounded executor, queue, coalescing, and analysis-authorization checks.

Expired source data is refused before publication. Remaining permitted messages can be rebuilt at the same canonical revision. Input and context timestamps retain their original 90-day limit. The periodic task stops when the scheduler closes or resets.

An owned preparation timer uses the same bounded executor to refresh question identities before their cache lifetime ends, independently of slow projection verification. Question-triggered recovery first checks whether the current publication can be reused; preparation alone does not rerun analysis.

After restart, preparation can use the startup binding for the verified active generation. A missing or mismatched binding requires cancellable verification before a currentness proof can be installed. The binding is checked against the live publication before it can support a read.

The interval is an approximate retry cadence, not a promise that a rebuild finishes within 30 seconds. Canonical checks and full generation work can take longer on large accounts. Failed authorization produces an unavailable or failed analysis state, not an unlicensed rebuild.

Each new analysis reads its admission from the local authorization store in one snapshot: an unlocked desktop, the account's current binding and grants, and exactly one matching capability licence. Nothing is remembered from an earlier answer. Stored messages are therefore analyzed after a restart without a connected extension, and another session that starts or ends refuses nothing. A change that lands while an answer is read counts from the next one. A locked desktop, a withdrawn or expired grant and a withdrawn binding refuse the next analysis. The periodic check asks again, so analysis continues once the authority is current.

## Verification and measurement

Run the focused tests and the [analytics regression baseline](qualification.md):

```powershell
python -m pytest tests/test_continuous_analytics.py tests/test_continuous_recovery.py tests/test_append_materialization_work.py
python tools/qualify_analytics_baseline.py --output $env:ANALYTICS_EVIDENCE_DIR/continuous-baseline
python tools/qualify_continuous_analytics.py --messages 1000 --query-samples 100 --output $env:ANALYTICS_EVIDENCE_DIR/continuous-workload
```

Each output directory must be new. The workload command uses isolated synthetic encrypted stores, with half the messages in one conversation and the remainder across 100 conversations. It records cold, forced unchanged, and one-message-update work; actual analyzer calls; conversation body reads; identity scans; publication time; process peak memory; and saved-question latency, including failures. It also compares the updated artifact with a full rebuild.

The forced unchanged phase measures rebuilding with reuse, not the ordinary unchanged no-op path. Query results retain unknown message-type coverage. A successful query timing does not qualify the no-reply classification or pricing accuracy.

Source scans, full graph serialization, validation, and generation writes remain workload costs. The [declared workload and acceptance targets](qualification.md) remain separate gates. This command does not establish installer size, physical-laptop performance, or production feature accuracy.

No model, runtime dependency, public protocol change, or additional database is required. Source-verification tokens and the date index also have an additive canonical migration, described in [Read verification](read-verification.md).

## Source catalog reuse

The canonical gateway can reuse an account catalog for the existing 60-second source-identity lifetime. The current transaction-maintained source token and identity must still match. The cache holds at most eight accounts, 4,096 conversations per account and 512 KiB of digest-key bytes in total, excluding Python overhead. It retains no message text. Returned maps are separate copies. Reads do not extend expiry.

Mutation, missing tracking, schema change or restart prevents ordinary cache reuse. Identity-cache clearing or expiry also removes the normal cache entry. A same-process HMAC proof minted by a full scan can rebind that exact identity after cache expiry only when a later transaction reads the same source token. Caller-owned canonical connections still read their own snapshot. Canonical witness transactions retain independent source checks and accept no raw worker-supplied digest; they may consume the authenticated process proof after independently matching its token, otherwise they use the complete identity path.

## Reconciliation cost

A successful complete currentness check can be reused while its open file, generation, source identity, pipeline and storage-change stamp remain identical. It has no time limit of its own. Each reuse still checks the completed witness and source expiry. This bounded metadata cache avoids reading an unchanged graph again at each scheduler poll. It is separate from activation receipts and never grants analysis authority.

When no positive proof matches, reconciliation checks the live binding. If it cannot reuse a verified startup binding, it verifies the stored generation without materializing a projection. The stamp covers the whole store, so a build or cleanup for one account also ends the proofs of the others. Cancellation prevents installation of a currentness proof.

A periodic check gives way to a newer build and to a recovery request for the same account. The check that the recovery runs itself gives way to a request for a newer revision. None of them waits for the verification to finish. An ended check says nothing about the analysis. The recovery checks the newer request next. From the second ended check in a row it asks for a build instead, and does so after every further one until the queue admits a build. A periodic check hands over its revision unless a build or a waiting request covers it. A check under way doesn't, because it may have read the store before the revision or before a cleanup. Once published, a build answers the requests that waited when it read its source.

For capacity measurements that need cold build followed directly by a real update, pass `--skip-unchanged-rebuild`. The report records that omission explicitly. It does not qualify forced unchanged rebuilds or make incomplete oracle verification a passing run. Keep the default workload for diagnosing repeated full-generation rebuild cost.

On Windows, workload phases also record process I/O transfer and operation deltas when available. These cover the benchmark process, including temporary files and logs; they are not database-only disk-write measurements. Do not compare them directly with physical-disk counters from a different platform.
