# ADR 0029: Bind cached source verification to database changes

- Status: accepted
- Amended: 2026-12-14 (account verification and single-source admission).
- Amended: 2026-12-17 (current source scope coverage).

<!-- CODE-VERIFY: Check source_tokens.py, canonical_source.py, pipeline.py, projection_activation.py, persistence/sql/0010_analytics_source_tokens.sql, legacy_analytics_v9/0009_analytics_source_tokens.sql, and migrations.py before changing source-proof or upgrade claims. -->

## Decision

Add per-account invalidation tokens to the canonical database. Source message, chat, account-revision, tombstone, and deletion-scope changes replace their token in the same transaction. Tokens are random identifiers, not content hashes or permission grants. Publication bookkeeping does not change them.

The analytics gateway may reuse a previously computed canonical digest only when the account, token, revision, and verified tracking schema still match. The process-local cache holds at most eight opaque account keys and scalar identities for 60 seconds. It stores neither message text nor conversation identifiers. Reads do not extend the deadline. Missing or altered tracking triggers disable reuse.

A full scan may also mint a process-local HMAC proof that binds the account, exact canonical identity, and source token. A later build or witness gate can reuse that scanned identity after the ordinary 60-second cache entry expires only when it independently reads the same current token. Restart invalidates the HMAC key. Missing tracking, malformed proof, a different token, or a different identity uses the existing scan or changed-source path.

When a caller needs the account digest, a cache miss performs the exact content scan under the caller's budget. A supplied transaction connection computes that digest from its own data and never shares cached identities. The digest format, graph activation witness and preview scope remain unchanged. Source tokens and process proofs cannot make an unverified generation visible.

An automatic licensed child under ADR 0057 uses the exact message as its input. Preparation reads the live source and checks its binding and eligibility in the canonical transaction. Neither the account token nor a cached digest can replace that check. Unrelated arrivals can change account freshness without changing the child's input.

Use an indexed date filter to select range evidence and all latest-message timestamp ties for reply questions. Verify exact instants after the coarse SQL filter. Keep inferred ordering, unknown message kinds, and history coverage explicit. Bound returned source records and SQL execution time; do not raise existing query limits.

Persist a small, immutable projection metadata row for question reads. Database triggers derive it from the projection document and reject inconsistent writes. Its lifetime follows the owning generation. Full graph and document validation remain required for publication.

Question preparation rechecks its prepared identity through the same token proof before the store confirms currentness. Ordinary proof checks keep the deadline of a resident entry. Publication renews the scalar entry only after the candidate's proof matches the live token. The publication gates retain their independent canonical authority checks.

## Current source scope coverage

The account token signals invalidation at account scope. The findings and queue inventories serve their own consumers, which can acknowledge and remove their entries. A chat display-name edit affects the canonical conversation document and rotates the token without recording a dirty scope or an inbox work item. Even a recorded append can coincide with such an edit elsewhere in the account. The implementation therefore continues to scan canonical content after a token change. Question preparation can populate the bounded conversation catalog during that scan.

## Consequences

The canonical database gains an additive migration, a source-token table, tracking triggers, and a date index. Existing conversation records are unchanged. The analytics database gains an additive metadata table and triggers. Normal migration backup and newer-schema refusal remain required.

The source-token migration originally occupied canonical version 9 on the analytics branch. After integration with main's version-9 catch-up migration, new and main-line databases apply the unchanged source-token SQL at version 10. Existing analytics-v9 databases retain their original ledger and source tokens, then apply catch-up at version 10. [ADR 0046](0046-canonical-migration-lineages.md) defines the two exact historical catalogs, full-prefix validation, backup and restore rules, and common future migrations.

This narrows repeated verification work without making database tokens authoritative facts. A cold or expired identity cache may still exhaust a bounded request. Background currentness checks can populate it independently of question requests.

Graph hashing encodes validated records one at a time, preserving the exact canonical JSON bytes and cancellation checks. Full-generation serialization, validation, and physical writes remain costs. No new model, dependency, process, or cloud service is introduced.

[Read verification](../analytics/read-verification.md) defines cache behavior and tests. ADRs 0009, 0019, 0020, and 0028 retain their authority, encryption, publication, and data-use rules. [ADR 0043](0043-bounded-analytics-questions.md) describes bounded, source-linked questions over these projections.
