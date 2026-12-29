<!-- CODE-VERIFY: app/analytics/message_analysis/follow.py app/analytics/message_analysis/position.py app/analytics/message_analysis/read.py app/analytics/message_analysis/rows.py app/analytics/message_analysis/thread.py app/analytics/canonical_source.py app/analytics/historical_derivation.py app/analytics/metrics.py app/analytics/analyzers.py app/analytics/enrichment.py app/analytics/graph_export.py app/analytics/graph_projection.py app/analytics/graph_identity.py app/analytics/opaque_refs.py app/models/analytics.py app/models/insights.py app/analytics/database.py app/analytics/sql/0053_message_analysis.sql app/analytics/sql/0054_retire_analysis_generations.sql app/analytics/nlp_report_maintenance.py app/analytics/nlp_report_read.py tests/report_oracle.py -->

# Rebuild equivalence contract

This contract defines deterministic analytics rebuilds and equivalence between incremental and clean state. It covers context, field classification, invariants, deletion, faulty controls, SQLite storage, and CI profiles. The `CODE-VERIFY` header identifies primary implementation sources.

## 1. Operating context and authority boundaries

Analytics is derived from canonical persistence and must satisfy two properties:

1. **Property A — Derived-State Determinism:**
   Given the same canonical input state and an identical `ReproducibilityContext`, two independent clean builds produce semantically equivalent derived projections and knowledge graphs.
   $$\text{Build}(C, R_1) \equiv_{\text{sem}} \text{Build}(C, R_2) \quad \text{where } R_1 = R_2$$
2. **Property B — Incremental-versus-Rebuild Convergence:**
   Given any valid sequence of canonical mutations applied incrementally to live derived stores, a subsequent clean rebuild from the final canonical snapshot under the same `ReproducibilityContext` produces identical semantic state and provenance.
   $$\text{Incremental}(C_0 \xrightarrow{\Delta^*} C_n, R) \equiv_{\text{sem}} \text{Rebuild}(C_n, R)$$

### 1.1 Rationale for the dual-objective split

Property A detects unstable clean builds. Property B detects differences between incremental updates and clean rebuilds.

### 1.2 Architectural authority

Canonical history owns accounts, messages and deletions. Live analytics stores message results and totals. The offline command builds a graph from a committed account snapshot. It neither supplies the live reads nor publishes a graph to a running worker.

## 2. Audited seams and codebase inventory

| Component | Responsibility |
|---|---|
| `HistoryRepository` and `HistoryAnalyticsSource` | Commit canonical changes and read a consistent `AccountReadModel` for export. |
| `MessageAnalysisFollower` and `MessageAnalysisWorker` | Apply changes, remove expired results, fill missing analysis and revisit stored results. |
| `ProjectionsDatabase` | Store rebuildable rows and reports. Migration 0053 creates the analysis tables and 0054 removes the obsolete generation tables. |
| `read_message_analysis` | Check positions and expiry while both database snapshots remain open. |
| `MessageAnalyzer`, `EnrichmentStage` and `app/analytics/metrics.py` | Compute message features and aggregates using the declared analyzer settings. |
| `export_account` and `RelationshipGraphProjector` | Build an offline `RebuildArtifact` with an `AnalyticsProjection`, nodes and edges. |
| `app/analytics/opaque_refs.py` and `app/analytics/graph_identity.py` | Derive stable domain-specific references and graph IDs. |

## 3. ReproducibilityContext definition

### 3.1 Context tuple specification and implementation mapping

`tests/state_models/analytics_oracle.py` defines `ReproducibilityContext`. Compare only runs with identical inputs.

| Fields | Source |
|---|---|
| `canonical_account_ref`, `canonical_view_revision`, `canonical_content_digest` | Production account reference and committed snapshot. The oracle computes the digest independently using the source token, or the canonical conversation content when the token is absent. |
| `pipeline_revision`, `pipeline_config_digest`, `analyzer_provenance` | Export format fields from `base_revision`, the cutoff date, `configuration_digest` and sorted analyzer names, revisions and configuration digests. |
| `graph_schema_version`, `retention_policy` | `relationship_graph.v2` and the retention period, basis and schema in `app/analytics/historical_derivation.py`. |
| `evaluation_clock` | Frozen UTC time used for row analysis and export. |
| `deterministic_seed`, `external_enrichment_provenance` | Test harness seed and an empty tuple. The baseline uses only local deterministic analyzers. |

### 3.2 Guarantee scope and boundary conditions

Use the same canonical history, settings, clock and eligibility on both sides of each comparison. Live reads exclude messages at or before the current account cutoff. A source excluded from analysis stays excluded after a rebuild. The worker clears the first minute early so that a result cannot expire while it is being read. Check the actual oldest source again before returning. For finite offline exports, subtract the account period from the first UTC midnight following the frozen time plus one hour. Unlimited exports omit the cutoff. Discard the result if the source changes during export. That boundary advances at 23:00 UTC. Compare each surface against its own time window.

## 4. Field taxonomy and inventory

Compare Semantic State and Provenance exactly. Lifecycle / Transient values may differ only where listed below.

### 4.1 Field classification inventory

| Model / Scope | Field Name | Classification | Invariant / Comparison Rule |
|---|---|---|---|
| Analysis rows and totals | Source references, time and order, counts, labels, missing results and coverage | Semantic State | Compare by canonical identity, including both sides of a moved message. Recompute totals from the surviving rows. |
| Analysis position | Epoch, revision, revision mark, completion and analyzer configuration | Provenance | Check against the same source history and analyzer before comparing results. |
| Analysis storage | Internal row numbers, work cursors, retry times | Lifecycle / Transient | Resolve references before comparison. Unfinished work cannot establish convergence. |
| `AnalyticsProjection` | `schema_version` | Provenance | Must equal `"3"` exactly |
| `AnalyticsProjection` | `availability` | Semantic State | Must equal `AvailabilityStatus.AVAILABLE` |
| `AnalyticsProjection` | `pipeline_revision` | Provenance | Exact string equality across builds under same context |
| `AnalyticsProjection` | `pipeline_config_digest` | Provenance | Exact SHA-256 match |
| `AnalyticsProjection` | `pipeline_identity_digest` | Provenance | Exact SHA-256 match (computed from revision + config) |
| `AnalyticsProjection` | `account_ref` | Provenance | Exact `a1:[0-9a-f]{64}` match |
| `AnalyticsProjection` | `source_revision` | Provenance | Exact match with `canonical_view_revision` |
| `AnalyticsProjection` | `projection_generation` | Lifecycle / Transient | The standalone export sets this wire field to 1. It has no role in live reads. |
| `AnalyticsProjection` | `canonical_content_digest` | Provenance | Exact SHA-256 match with canonical snapshot |
| `AnalyticsProjection` | `graph_digest` | Semantic State | Exact SHA-256 match (computed over normalized nodes & edges) |
| `AnalyticsProjection` | `analyzers` | Provenance | Exact list equality of `AnalyzerProvenance` records |
| `AnalyticsProjection` | `window` | Semantic State | Exact equality of `AnalyticsWindow` (scope, start, end) |
| `AnalyticsProjection` | `message_enrichments` | Semantic State | Exact list equality grouped by `conversation_ref` and in published message order within each conversation |
| `MessageEnrichment` | `source_ordinal` | Revision-specific | Absent in v2. Exact original ordinal in v1. The canonical source still retains its ordinal. |
| `AnalyticsProjection` | `conversation_metrics` | Semantic State | Exact list equality ordered by `conversation_ref` |
| `AnalyticsProjection` | `creator_metrics` | Semantic State | Exact record equality across all metric values |
| `AnalyticsProjection` | `graph` | Semantic State | Exact equality of `GraphProjectionSummary` counts |
| `AnalyticsProjection` | `projection_digest` | Provenance / Composite | Compare clean export digests. Convergence compares the underlying semantic fields and provenance separately. |
| `RebuildArtifact` | `nodes` | Semantic State | Set equality of normalized `GraphNode` records |
| `RebuildArtifact` | `edges` | Semantic State | Set equality of normalized `GraphEdge` records |
| `GraphNode` | `node_id` | Semantic State | Stable semantic identity across equivalent builds (currently implemented via `graph_id(...)` in `app/analytics/graph_identity.py`). Requirement is stable semantic identity, not immutable adherence to the helper function. |
| `GraphNode` | `account_ref` | Semantic State | Exact `a1:[0-9a-f]{64}` match |
| `GraphNode` | `kind` | Semantic State | Exact `GraphNodeKind` enum match |
| `GraphNode` | `occurred_at` | Semantic State | Exact UTC ISO-8601 timestamp match |
| `GraphNode` | `properties` | Semantic State | Exact dictionary equality of validated properties. Message nodes omit `source_ordinal` in v2 and retain it in v1. |
| `GraphEdge` | `edge_id` | Semantic State | Stable semantic identity across equivalent builds (currently implemented via `graph_id(...)` in `app/analytics/graph_identity.py`). |
| `GraphEdge` | `account_ref` | Semantic State | Exact `a1:[0-9a-f]{64}` match |
| `GraphEdge` | `source_id` | Semantic State | Exact node ID reference match |
| `GraphEdge` | `target_id` | Semantic State | Exact node ID reference match |
| `GraphEdge` | `relation` | Semantic State | Exact `GraphRelation` enum match |
| `GraphEdge` | `occurred_at` | Semantic State | Exact UTC ISO-8601 timestamp match |
| `GraphEdge` | `sequence` | Semantic State | Exact equality. Message edges carry null in v2 and their original integer in v1. Compare every directed PRECEDES endpoint, UTC time and interval. |
| `GraphEdge` | `properties` | Semantic State | Exact dictionary equality of validated properties. |
| `ConversationMetrics` | All count fields (`message_count`, etc.) | Semantic State | Exact non-negative integer equality |
| `ConversationMetrics` | Floating-point metrics (`average_response_seconds`, etc.) | Semantic State | Exact IEEE-754 64-bit float equality; tolerance of `1e-9` permitted only if cross-architecture compiler differences occur. |
| `ConversationMetrics` | Distribution maps (`sentiment_counts`, `topic_counts`, etc.) | Semantic State | Exact dictionary equality |
| `CreatorMetrics` | All metric counts and totals | Semantic State | Exact integer / float equality |
| `MessageEnrichment` | `sentiment`, `topic_entities`, `engagement` | Semantic State | Exact equality of nested analyzer result models |

## 5. Invariant and oracle matrix

The checks below apply to the live rows, the offline export or both, as specified.

| # | Invariant | Testable Assertion | Verification Method | Falsifier Trigger |
|---|---|---|---|---|
| 1 | **Canonical position** | Live reads and exports match the revision of their input snapshot. | Check both store positions and compare the export revision with the account. | Return rows from before a removal. |
| 2 | **Canonical digest** | `projection.canonical_content_digest == canonical_identity(build_snapshot).content_digest` | Compute SHA-256 digest over that canonical snapshot and verify exact match in projection metadata. | `BrokenProvenanceAdapter`: computes digest over partial canonical state or corrupts digest string. |
| 3 | **Pipeline provenance** | `projection.pipeline_revision == ctx.pipeline_revision` and `projection.pipeline_config_digest == ctx.pipeline_config_digest` | Verify pipeline code revision and configuration hash match execution context exactly. | Invalidate config parameter; verify pipeline identity digest changes. |
| 4 | **Analyzer provenance** | `projection.analyzers == sorted(ctx.analyzer_provenance)` | Verify every analyzer name, revision, and config digest matches expected analyzer set. | Alter analyzer configuration or revision; assert mismatch detected. |
| 5 | **Message identity** | For all messages $m \in \text{account}$, `message_ref(acc, conv, m.id)` is invariant across builds. | Verify message reference mapping remains identical across retry, rebuild, and incremental runs. | `BrokenIdentityAdapter`: introduces non-deterministic random salts or sequence-dependent message IDs. |
| 6 | **Participant identity** | Participant opaque refs `p1:...` remain identical regardless of ingestion order or chat sequence. | Reorder chat arrival order in canonical store; verify participant references do not change. | Reordering participant discovery flips participant IDs. |
| 7 | **Conversation identity** | Conversation opaque refs `c1:...` map deterministically from `(creator_account_id, conversation_id)`. | Assert exact conversation ref match across clean rebuilds and incremental paths. | `BrokenIdentityAdapter`: modifies conversation hash logic. |
| 8 | **Metric equivalence** | Rebuilt and incremental message counts and totals agree. | Compare complete rows, recomputed sums and canonical expectations. | `BrokenMetricAdapter` increments the creator message count. |
| 9 | **Enrichment equivalence** | `norm(rebuilt.message_enrichments) == norm(incremental.message_enrichments)` | Group by conversation reference. Compare the ordered list to the canonical messages by UTC instant, winning stream epoch, winning source sequence and message ID. A move changes both affected adjacencies. | Non-deterministic tie-breaking in topic or sentiment classification. |
| 10 | **Topic/entity identity** | Equal taxonomy and normalized values yield identical references. | Independently derive topic and entity identities. | `ForgedTopicEntityIdentityAdapter` repairs graph shape after replacing an ID. |
| 11 | **Graph nodes** | Exported nodes equal those derived from canonical state. | Compare IDs, kinds, timestamps and properties. | Change a node property in both outputs. |
| 12 | **Graph edges** | Exported edges equal those derived from canonical state. | Compare ID, endpoints, relation, sequence, timestamps and properties. | `BrokenGraphAdapter` omits one edge. |
| 13 | **Graph identity** | Stable semantic identity: for all nodes and edges, IDs are generated deterministically from partition, kind, and canonical identity components without stateful or execution-order counters. | Assert node and edge IDs are identical between clean builds from the same canonical state. | `BrokenIdentityAdapter`: uses auto-incrementing row IDs instead of stable semantic identity. |
| 14 | **Graph digest** | `rebuilt.projection.graph_digest == incremental.projection.graph_digest` | Verify SHA-256 graph digest over sorted canonical node/edge serialization matches. | Inject extraneous whitespace or order variation in graph digest computation. |
| 15 | **Referential closure** | Both endpoints of every edge exist in the exported node set. | Resolve the endpoints independently. | `BrokenDeletionClosureAdapter` points to a removed node. |
| 16 | **Publication freshness** | An incomplete or stale position cannot supply live results. | Mutate canonical state before the next worker step and during a read. | Return stale results while behind or after a removal. |
| 17 | **Retry/rebuild metamorphism** | Redundant deliveries leave semantic state unchanged. | Replay the same mutation, settle the worker and compare with a fresh store. | Count a delivery twice. |
| 18 | **Clock determinism** | Live expiry and export membership each follow their specified cutoff. | Freeze the clock, repeat the build and advance across each boundary. | Keep an expired source or advance a day too soon. |
| 19 | **Config sensitivity** | Comparison requires explicit revision and configuration provenance. | Change analyzer settings and check that contexts differ. | Accept results under a different analyzer identity. |

## 6. Deletion-focused equivalence profile

Deletion handling is the primary source of incremental-versus-rebuild divergence in derived analytics. A dedicated deletion-focused equivalence profile must be maintained in the test suite.

### 6.1 Lifecycle sequence for deletion equivalence

The test harness exercises the following mandatory adversarial sequence:
```
[Create Canonical Entities] ──> [Incremental Analytics Update] ──> [Assert Derived State Present]
                                                                             │
                                                                             ▼
[Clean Rebuild from Post-Delete] <── [Assert Referential Closure] <── [Tombstone / Soft-Delete]
                │                                                            │
                ▼                                                            ▼
[Compare Incremental vs Clean] <────────────────────────────── [Replay Stale Retries / Delays]
```

### 6.2 Strict absence assertions

Following a canonical deletion event (chat tombstone, message deletion, or account purge), the test harness asserts strict absence of deleted material from all derived surfaces:

1. **Metrics Exclusion:**
   - Deleted messages must not contribute to `message_count`, `turn_count`, `response_opportunity_count`, `responded_count`, or spend metrics in either `ConversationMetrics` or `CreatorMetrics`.
   - If an entire conversation is tombstoned, its `ConversationMetrics` record must be completely absent from `AnalyticsProjection.conversation_metrics`.
2. **Enrichment Exclusion:**
   - Zero `MessageEnrichment` records with `message_ref` corresponding to deleted messages may appear in `AnalyticsProjection.message_enrichments`.
3. **Graph Retraction:**
   - Message nodes corresponding to deleted messages must be absent from `nodes`.
   - If a participant has no remaining non-deleted messages or conversations, the participant node must be retracted.
   - All incident edges (`SENT`, `RECEIVED_BY`, `CONTAINS`, `PRECEDES`, `EXPRESSES_AFFECT`, `HAS_ENGAGEMENT_STATE`, `MENTIONS_TOPIC`, `MENTIONS_ENTITY`) must be retracted.
4. **Referential closure**
   - Resolve every exported edge against the surviving node set. A matching digest alone cannot establish closure.
5. **Current reads**
   - A reader must refuse a result from before a removal. The worker must clear the affected rows, mentions and totals, including after a restart or missed notification.

## 7. Permanent oracle falsifiers

`tests/hardening/falsifiers/analytics_falsifiers.py` injects the following faults. Each test must observe rejection for the intended reason.

- `BrokenMetricAdapter` increments the creator message count.
- `BrokenProvenanceAdapter` replaces the source digest.
- `BrokenIdentityAdapter` assigns a message reference from traversal order.
- `BrokenGraphAdapter` omits an edge.
- `BrokenDeletionClosureAdapter` leaves an edge pointing to a removed node.
- `BrokenDerivedDeletionAdapter` retains a deleted message in the count.
- `ForgedTopicEntityIdentityAdapter` changes an identity and repairs the graph structure.

Inject the same false metric or reference into both exports as well. A comparison between two equally wrong results would pass. The independent canonical calculation must reject both. Also test a stale total with a correct source position.

## 8. Persistent SQLite store qualification

Packaged-runtime evidence must cover configuration, recovery and durability for stored rows and reports.

### 8.1 SQLite configuration profile

The analytics database inherits the production profile from `app/persistence/database.py`.

```text
Database Class:     ProjectionsDatabase -> ProjectionsSQLite -> LocalSQLite
Pragmas Applied:
  PRAGMA journal_mode = WAL;
  PRAGMA synchronous = FULL;
  PRAGMA foreign_keys = ON;
  PRAGMA busy_timeout = 5000;
Key Scope:          "analytics-projection" (SQLCipher encrypted via LocalSQLite)
Connection Model:   Tracked connection factory (_TrackedConnection) with in-process lifecycle locks
Writer Model:       SQLite BEGIN IMMEDIATE writer serialization across check_same_thread=False connections
Integrity Checks:   PRAGMA integrity_check == "ok"; PRAGMA foreign_key_check empty
```

### 8.2 Position and read checks

1. `MessageAnalysisWorker` compares `message_analysis_accounts` with `canonical_revision_marks`. The `continues` check requires the same history and a retained mark for the stored position, with enough history to finish applying changes. A gap or fork requires a fresh comparison.
2. A write transaction checks that the starting position still matches. It changes rows, totals and position together. A partial batch can record a new head before all changes have been applied.
3. `read_message_analysis` pins both snapshots. The `at_head` check requires matching `epoch`, `revision` and `mark`, an `applied` revision at that head, and a null `compared` cursor. Missing, incomplete or expired source state raises `MessageAnalysisUnavailable`. Analyzer coverage is a separate check. Rows still awaiting computation cannot count as completed results.
4. Before returning, `MessageAnalysisFollower` checks the database owner, the removal boundary and expiry again. An append may advance the head after the snapshots were pinned. A removal must prevent a stale answer.
5. The offline command serializes and reads back the artifact, checks `graph_matches_projection` and rechecks the account, canonical identity and time cutoff. A mismatch prevents export.

### 8.3 Upstream SQLite durability advisory evaluation and qualification status

- **Dated Local Observation (2026-09-09):** Local environment probe records Python 3.13.6, `sqlcipher3==0.6.2`, SQLite 3.51.1, and SQLCipher 4.12.0 community.
- **Upstream Advisory Evaluation:**
  - The official SQLite WAL-reset advisory identifies a database corruption risk affecting versions 3.7.0 through 3.51.2, fixed in SQLite 3.51.3 (with backports 3.44.6 and 3.50.7). Sources: [SQLite WAL Reset Bug](https://sqlite.org/wal.html#walresetbug) and [SQLite Release 3.51.3](https://sqlite.org/releaselog/3_51_3.html).
  - The failure trigger requires WAL mode combined with two or more connections to the same database across separate threads or processes exhibiting concurrent write and checkpoint behavior.
  - SQLCipher 4.14.0 incorporates SQLite 3.51.3 and strongly recommends that all WAL-mode applications upgrade: [SQLCipher 4.14.0 Release](https://github.com/sqlcipher/sqlcipher/releases/tag/v4.14.0).
  - In the current codebase, `app/persistence/database.py` enforces WAL mode (`PRAGMA journal_mode = WAL`) and synchronous FULL (`PRAGMA synchronous = FULL`), with `check_same_thread=False` connections that serve one read or transaction at a time. In-process `_connection_locks` serialize native open/close transitions and exclusive lifecycle changes, but individual transaction `BEGIN IMMEDIATE` and commit operations execute outside those locks. While SQLite `BEGIN IMMEDIATE` provides writer serialization, multiple concurrent application connections/threads and active SQLite checkpoint behavior remain relevant and unexcluded.
  - Consequently, the local development profile cannot be qualified as unaffected by the upstream advisory. (No claim is made that corruption has occurred).
- **Fixed runtime and hosted qualification:**
  - `packaging/sqlcipher/` builds a checksum-pinned Windows wheel with SQLCipher 4.17.0 and SQLite 3.53.3. Runtime probes verify encrypted readback, wrong-key rejection, integrity checks, and the native versions loaded by Python and the frozen executable.
  - Hosted Windows CI and release-package runs must build and probe that wheel and retain its provenance before file-backed analytics stores are considered production-equivalent.
  - Version numbers and advisory ranges are dated observations. Re-evaluate current upstream advisories against every deployed runtime.

### 8.4 Independent report reconstruction

Graph export equivalence and report equivalence have different inputs. Compare a report for the same selected account, retained source versions, task declarations, eligible contributions, normalization rules and time window. Preserve source evidence, spans, ordering, counts, task coverage, availability and refusal decisions. A fresh publication ID after reconstruction is expected. A previously registered quote must never acquire the replacement ID.

The independent reader in `tests/report_oracle.py` derives the expected population from canonical inputs. `tests/test_report_maintenance.py` compares that population with incremental output, including replacement during acknowledgement, replay after a crash, removal and store loss. `tests/test_recurring_report_route.py` checks the authenticated read boundary. Incomplete pages of maintenance cannot establish equivalence. Neither a matching count nor a graph digest can replace the source comparison.

## 9. CI shrinking benchmark design

Generated analytics tests use bounded CI profiles.

### 9.1 Named benchmark profiles

CI uses the named profiles below. Stress profiles are available for local runs.

| Profile Name | Target Suite | Starting Examples | Canonical Mutations / Example | Clean Rebuild Passes | Backend | Purpose |
|---|---|---:|---:|---:|---|---|
| `analytics_determinism_fast` | Clean rebuild determinism | 30 | Generated account snapshot | 2 clean builds / example | In-memory | Broad determinism exploration |
| `analytics_convergence_fast` | Incremental convergence | 6 | 14 | 2 clean comparisons | Temporary SQLCipher files | Incremental results and clean builds agree |
| `analytics_deletion_fast` | Deletion equivalence | 4 | 11 | 3 clean comparisons | Temporary SQLCipher files | Deletion retraction and referential closure |

### 9.2 CI performance budget and response measure

- **Critical-Path Budget:** Generated ingestion and analytics assurance must add $\le 5\%$ to the p95 pull-request critical-path duration.
- **Hard Review Threshold:** Any addition $> 10\%$ requires an explicit architectural performance trade-off review. If budget pressure arises, the example count must be scaled down before reducing transition coverage or removing invariant assertions.
- **Shrinking Benchmark:** Measure passing runs and falsifier failures, including Hypothesis shrinking and minimized traces.
- **Dynamic Version Measurement:** Python version, SQLite runtime version, SQLCipher version, and Hypothesis version must be captured dynamically from the executing environment rather than hard-coded into architecture contracts.

## 10. Known discrepancies and verification

### 10.1 Identified normative discrepancies

| # | Seam / File | Observed Code Behavior | Normative Architecture Requirement | Disposition |
|---|---|---|---|---|
| D01 | `app/canonical/read_models.py` | `AccountReadModel` is canonically owned and imported directly by analytics, persistence, and transport. | Canonical read models have explicit canonical ownership without a transport dependency. | Resolved: `AccountReadModel` is owned by the canonical namespace. |
| D02 | `app/bootstrap.py` | Bootstrap uses `create_canonical_repositories` to construct persistence-owned resources, creates one `HistoryAnalyticsSource` over the `HistoryRepository`, passes repositories to transport, and injects the independent read source into analytics. | Transport does not receive or hold analytics read sources, and persistence returns persistence-owned resources only. | Resolved: bootstrap owns canonical analytics-adapter composition. |
| D03 | `app/analytics/message_analysis/follow.py` and `app/analytics/graph_export.py` | Message analysis uses a clock. Export takes a cutoff. | Determinism requires identical time bounds within each surface. | Freeze `ReproducibilityContext.evaluation_clock` and derive each cutoff from it. |
| D04 | `app/analytics/metrics.py` | Division-by-zero handling in metrics calculators (e.g. `response_coverage`, `average_response_seconds`) returns `None` or `0.0`. | Derived metrics must have strict deterministic sentinels to avoid IEEE-754 NaN/inf values. | `AnalyticsModel` specifies `allow_inf_nan=False`. Contract codifies `None` as absent indicator and `0.0` as zero value. |

### 10.2 Executable verification

- `tests/stateful/test_analytics_determinism.py` compares two clean builds under one frozen `ReproducibilityContext`.
- `tests/stateful/test_analytics_equivalence.py` compares incremental projection state with a clean rebuild and exercises deletion closure.
- `tests/state_models/analytics_oracle.py` independently computes semantic values, provenance, identities, graph structure, and referential closure.
- `tests/hardening/falsifiers/analytics_falsifiers.py` proves that metric, provenance, identity, graph, deletion, and publication faults are detected.

Local results do not replace hosted performance measurements. Hosted and packaged Windows checks record their own versions, timings, and runtime evidence.
