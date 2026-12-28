# ADR 0036: Bind activation to a verified content epoch

- Status: superseded by [ADR 0061](0061-analysis-rows-that-follow-the-messages.md) on 2026-12-28
- Amended: 2026-12-14 (separate report assurance from graph receipts).
- Amended: 2026-12-23 (reuse the scheduler's check while the storage stamp matches).
- Amended: 2026-12-23 (keep the proof of the active publication past an erasure).

<!-- CODE-VERIFY: Check validation_receipt.py, source_tokens.py, pipeline.py, sqlite_projection_store.py, and projection_activation.py before changing proof-reuse claims. -->

## Decision

Staging independently validates the candidate's persisted projection and graph. A process-local receipt can carry that result to activation when the database proves that the checked content has not changed.

The analytics database maintains a monotonic content epoch through insert, update and delete triggers on projection, graph, cache and query-metadata tables. The receipt binds the exact store, schema cookie, content epoch and generation metadata. It is captured only when the stamp is unchanged across validation and retained only after the validation transaction commits.

Activation consumes a receipt once, inside its existing immediate transaction. That transaction excludes competing writers until the active-generation change commits. The receipt expires after 60 seconds; at most eight receipts are retained. The exact tracking-trigger definitions and catalog version must match the reviewed contract. No receipt is persisted or accepted from a caller.

A missing, expired, evicted or mismatched receipt requires independent full validation. Changes to tracked generation content, the schema, store identity or bound generation fields invalidate reuse. A future catalog version disables reuse until its tracked tables are reviewed. Startup, recovery, explicit artifact reads and backup retain their full validation paths.

### Proof of the active publication

The process-local proof that a writer reuses for the active selection under ADR 0020 binds the same store, schema and content epoch. Two writers change tracked content without touching a row that this proof covers: the collection of retired generations and the findings erasure, which records its own progress. Each can hand the proof on to the stamp at the end of its own transaction, after the commit and only if the proof matched before the first write of that transaction. Any other tracked write, a changed schema or trigger, another file or a restart ends the proof. Receipts and currentness proofs are never handed on.

## Authority and retention

The canonical witness, live source identity, publication epoch, current owner and predecessor compare-and-swap remain required. Receipts do not authorize analysis or bypass source-time expiry. Updates that only advance publication status, lease or witness metadata are checked by the existing activation protocol rather than treated as graph changes.

The content epoch covers logical SQL changes. It does not claim protection against a privileged process rewriting the encrypted file or deliberately replacing the schema and its version counters. SQLCipher integrity checks and the existing storage trust boundary remain in force.

### Findings publication

Graph receipts do not certify reports. Findings maintenance depends on the trusted local writer, transactional change tracking, verified schema and triggers, conditional acknowledgement and the read checks in ADR 0057. A normal read does not recompute the full contribution inventory. It can detect invalidated eligibility and mismatches at the locations it checks. It cannot prove the absence of an unrelated, internally consistent logical error. Independent reconstruction tests the derivation. File integrity checks and recovery retain their separate scope.

## Consequences

This narrows ADR 0031's repeated-scan requirement: activation requires either an unchanged live receipt for an independently checked candidate or another complete check. It does not replace data validation with a comparison of supplied digest strings.

The new epoch adds write overhead, including on cold builds. Measurement must include that cost. Logical account construction, projection encoding and physical copying of cache data remain separate costs. The change adds one rebuildable analytics migration and no dependency, model, database file or writer process.

The canonical witness repository still checks the current source token and tracking schema inside its own transaction. Its eight-entry, 60-second identity cache can reuse identities it scanned itself. It may also accept a process-local HMAC proof minted by the analytics source's full scan, but only after independently matching the proof's account, exact identity and current token. A raw supplied digest is never a proof. Source edits, rollback, missing tracking, malformed proof or restart require the existing changed-source or scan path.

## Scheduler currentness

Periodic reconciliation can reuse a positive result from a complete validated projection read. This separate process-local cache holds at most eight metadata proofs. A proof has no time limit of its own. Each read checks the open file, active generation, canonical identity, pipeline configuration, completed witness, content epoch and schema, and any difference ends the proof. Source expiry is checked against the original earliest message time on every hit.

Every table that the complete check reads raises the content epoch on insert, update and delete, or refuses the change. The generation's own row and its publication state do not: each read compares the row, and its publication epoch cannot be removed or renamed. SQLCipher's page authentication and the file check at the start keep their own rules.

An analysis is therefore not verified in full again while its proof is kept and the store does not change. A build or cleanup ends the proof, and a ninth account evicts one. The binding that a start verified has no time limit either. Repeating the verification would find only what the content epoch does not claim to cover: a file rewritten outside the storage layer, or a stored page that went bad after it was checked. Page authentication reports a damaged page when a read, a build or a file check reaches it. A rewrite by a process that has the key is found only where one of them can recognize it. No timer looks for either.

An invalid, missing or changed proof uses the complete read path. A changed source revision or unavailable projection returns not-current and leaves recovery to normal admission. The cache does not return message or graph data, authorize analysis, or replace explicit projection reads. Missing tracking, restart and catalog changes disable reuse until an independent read succeeds.
