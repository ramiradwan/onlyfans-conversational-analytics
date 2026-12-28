# ADR 0028: Recompute changed conversations within full analytics generations

- Status: superseded by [ADR 0061](0061-analysis-rows-that-follow-the-messages.md) on 2026-12-28
- Amended: 2026-12-14 (separate graph and findings maintenance).

## Decision

Use conversation input digests to reuse unchanged metrics, message analysis, and conversation-local graph records. Store optional fragments in the existing encrypted analytics database. They are derived records, not canonical authority.

The canonical gateway streams the same account identity used by publication validation. It also records conversation digests, then loads changed conversations individually. Streaming does not remove the cost of reading canonical content to verify its digest.

A fragment is reusable only from a completed, active generation and for the exact account, conversation inputs, analysis configuration, metric definition, and retained source window. Undeclared analyzer inputs and custom graph projectors use the full computation path.

Combine the retained conversation parts into one graph. Resolve shared nodes by stable identity and reconstruct participant timelines from current conversation metrics. Removed conversations contribute no nodes or edges.

Graph publication remains a full, validated generation replacement. No partial graph becomes visible, and no correctness rule depends on an atomic transaction across databases. The canonical witness uses the unchanged identity format and admission rules.

The existing scheduler reconciles canonical state periodically as well as after notifications. It recovers missed notifications, failed startup attempts, and source expiry through normal analysis admission. Reconciliation stops with the scheduler. It is not a new broker, process, or authority.

A findings-only change leaves the graph alone. The canonical transaction records affected messages, conversations or the whole account. The scheduler applies that work to relational report rows under ADR 0057. It can replace an account's rows when incremental repair lacks a trustworthy starting point. Each report read requires a complete cut, even while maintenance is paged.

## Consequences

Optional fragment records are bounded, immutable after staging, and removed when their generation retires or is deleted. Source expiry vetoes reuse. A cold or invalidated cache recomputes the permitted result.

Whole-generation serialization, validation, writes, and canonical digest scans remain. Reduced conversation computation does not establish a large-account latency or memory guarantee.

No runtime package, model download, or public schema is required. [ADR 0029](0029-source-verification-tokens.md) governs cached source verification and its canonical metadata. [Continuous analytics](../analytics/continuous-processing.md) defines limits, lifecycle behavior, and measurements.

The authority, encryption, publication, retention, and authorization requirements in ADRs 0009, 0019, 0020, and 0027 remain in force. [ADR 0043](0043-bounded-analytics-questions.md) describes bounded, source-linked questions over these projections.
