# ADR 0029: Track changes to an account's source data

- Status: accepted
- Amended: 2026-12-14 (account verification and single-source admission).
- Amended: 2026-12-17 (current source scope coverage).
- Amended: 2026-12-28 (retire cached generation proofs under ADR 0061).

<!-- CODE-VERIFY: Check source_tokens.py, canonical_source.py, query_canonical.py, persistence/sql/0010_analytics_source_tokens.sql, legacy_analytics_v9/0009_analytics_source_tokens.sql, and migrations.py before changing source or upgrade claims. -->

## Decision

Add per-account invalidation tokens to the canonical database. Source message, chat, account-revision, tombstone, and deletion-scope changes replace their token in the same transaction. Tokens are random identifiers, not content hashes or permission grants. Publication bookkeeping does not change them.

Read the token and canonical revision together in the caller's transaction. Verify the tracking table and trigger definitions on first use, on a schema change and at least every 60 seconds during use. A failed check or malformed token makes this observation unavailable. Only the schema check can be reused. No cached account digest or process proof can establish freshness.

An automatic licensed child under ADR 0057 uses the exact message as its input. Preparation reads the live source and checks its binding and eligibility in the canonical transaction. Neither the account token nor a cached digest can replace that check. Unrelated arrivals can change account freshness without changing the child's input.

Use an indexed date filter to select range evidence and all latest-message timestamp ties for reply questions. Verify exact instants after the coarse SQL filter. Keep inferred ordering, unknown message kinds, and history coverage explicit. Bound returned source records and SQL execution time; do not raise existing query limits.

## Current source scope coverage

A chat display name can change in the same transaction as an append elsewhere in the account. The edit changes the token even if it leaves no entry in the findings or inbox queue. Neither queue proves that all inputs are unchanged.

Report processing checks the token during and after its reads. The offline export checks the result against the same read-only snapshot and verifies that the file has not been replaced. [Questions](../analytics/questions.md) bind their cursor to the observed source, row position, retention window and reading progress. [Read verification](../analytics/read-verification.md) describes the checks before a response.

## Consequences

The canonical database retains its source-token table, tracking triggers and date index. The analysis rows under ADR 0061 replace the question metadata previously attached to a whole generation. The old metadata remains in the migration history. Normal migration backup and newer-schema refusal remain required.

The source-token migration originally occupied canonical version 9 on the analytics branch. After integration with main's version-9 catch-up migration, new and main-line databases apply the unchanged source-token SQL at version 10. Existing analytics-v9 databases retain their original ledger and source tokens, then apply catch-up at version 10. [ADR 0046](0046-canonical-migration-lineages.md) defines the two exact historical catalogs, full-prefix validation, backup and restore rules, and common future migrations.
