# ADR 0020: Separate the Bridge read model from the analytics projection store

- Status: accepted
- Amended: 2026-12-14 (independent findings in the existing analytics store).
- Amended: 2026-12-18 (serve analytics as of the published revision).
- Amended: 2026-12-19 (version individual analytics facts and their dependencies).
- Amended: 2026-12-19 (verify the transition from a witnessed analytics publication).
- Amended: 2026-12-19 (remove unused analysis and graph rows from the inbox).
- Amended: 2026-12-19 (read Summary from verified conversation totals).
- Amended: 2026-12-19 (verify the full selection in message order).
- Amended: 2026-12-19 (build analytics from a verified predecessor).
- Amended: 2026-12-19 (order derived messages by stable source coordinates).
- Amended: 2026-12-24 (remove an unusable inbox or analytics file once its replacement is open).
- Amended: 2026-12-24 (analysis rows without activation, ADR 0061).
- Amended: 2026-12-27 (Summary during cleanup, ADR 0061).
- Amended: 2026-12-28 (message locations follow the retained revision marks, ADR 0061).
- Supersedes: the three-file count in the ADR 0009 decision-outcome headline, the `projections.sqlite3` authority-table row in ADR 0009, and the projection-ownership sentence in ADR 0010, for the placement of derived output only

## Context and problem statement

ADR 0009 records three local SQLite files and assigns graph, search, analytics aggregates, and Bridge read models to one of them. ADR 0010 restates that assignment and places analytics, NLP, and LPG output in the same file.

The runtime declares four database paths (`app/core/config.py:34-40`), and first-run configuration writes all four into the runtime configuration file (`app/core/first_run.py:110-115`). The fourth file, `analytics-projections.sqlite3`, is not a second copy of the third. It has its own migration catalog (`app/analytics/database.py:77-84`), its own schema identity (`app/analytics/sql/0004_topic_property_pair.sql:28-35`), its own key scope (`app/analytics/database.py:75`), its own readers, and an activation model that is not the two-slot model ADR 0010 specifies.

No accepted decision states what the fourth file owns, which store answers a given read, or how its visible generation is resolved. ADR 0019 names all four files but decides encryption only.

## Decision drivers

- Describe the persistence topology the runtime creates rather than an earlier intended one.
- Leave canonical authority and the ADR 0009 rebuild contract unchanged.
- Resolve the activation semantics of the fourth store, so that adding a database does not leave visibility undefined.
- Keep every statement in ADR 0009 and ADR 0010 that this correction does not require in force.

## Considered options

### Treat the fourth file as an implementation detail of the third

The authority table could keep one projection row and leave the analytics store undocumented.

Trade-offs: the two stores have different schemas, activation models, readers, and failure behavior. One row cannot state which store answers a query, which activation ledger governs it, or what deleting either file costs.

### Merge the two projection stores into one file

The Bridge read model and the analytics projection could share one file and one transaction.

Trade-offs: each store carries a separately versioned migration catalog, so a shared file fails migration-checksum validation on open (`app/core/config.py:37-39`), and the analytics store factory rejects a shared path outright (`app/analytics/factory.py:66-70`). The Bridge read model advances incrementally per canonical revision into an alternating slot, while the analytics store builds immutable whole generations; one file would impose one lifecycle on both.

### Record four stores and state each projection store's activation model

Each file receives an authority row, and each projection store states how a reader resolves the visible generation.

Trade-offs: two rebuildable stores mean two build paths, two quarantine paths, and two canonical activation ledgers to reconcile at startup.

## Decision outcome

Choose **four local SQLite files, with two independent rebuildable projection stores, each carrying its own activation model and its own canonical witness ledger**.

### File layout and authority

Mutable data continues to live in the platform-native per-user application-data directory.

| File | Authority and contents | Backup and rebuild status | Schema and wiring |
| --- | --- | --- | --- |
| `auth.sqlite3` | Local authentication and local provisioning state: WebAuthn enrollments (`app/persistence/auth_sql/0001_local_authentication.sql:27-37`), Bridge sessions and their CSRF digest (`:61-79`), challenges (`:81-122`), Agent pairings (`:39-59`), runtime tickets (`:124-159`), the `consumed_at`/`invalidated_at` tombstone columns that retire a spent challenge or ticket in place and drop it from the live-lookup indexes (`:103-104`, `:139-140`, `:174-179`), revocation state and bindings (`:1-8`, `:161-172`), verified grant references (`:10-25`), the installation key reference (`app/persistence/auth_sql/0002_installation_key_reference.sql:1-18`), the authorization epoch (`app/persistence/auth_sql/0003_authorization_epoch.sql:1-4`), provisioning candidates (`app/persistence/auth_sql/0006_provisioning_state.sql:1-11`), authorized account bindings (`app/persistence/auth_sql/0007_authorized_account_bindings.sql:1-22`), claim submissions (`app/persistence/auth_sql/0008_claim_submissions.sql:1-16`), the onboarding progress outbox (`app/persistence/auth_sql/0009_onboarding_progress_outbox.sql:1-31`), and this file's `schema_migrations` ledger of applied version, name, checksum, and timestamp, written by the shared migration runner rather than by any catalog file (`app/persistence/migrations.py:212-222`, `:309-311`) | Authoritative; required for same-installation authentication recovery | `app/persistence/auth.py:609-618`; `app/persistence/auth_sql/` |
| `canonical.sqlite3` | Accepted raw ingest (`app/persistence/sql/0002_history_acquisition.sql:296-312`), source stream identities and ingest checkpoints (`:1-19`), stream epochs (`:29-37`), deduplication evidence: per-event fingerprints under a unique source sequence (`:304`, `:307-308`), per-entity content hashes (`:226`, `:244`), and a material-conflict unique index (`:284-294`), snapshot staging and committed-snapshot records (`:39-64`, `:66-85`, `:87-120`, `:122-156`, `:193-217`, `:314-328`), account chats and messages (`:219-253`), tombstones (`:259-269`), conflicts (`:271-282`), coverage state (`:330-364`), durable projection work (`:366-375`), the Bridge revision allocator (`:21-27`), launcher handoffs (`:398-403`, `app/persistence/sql/0006_launcher_session_handoff.sql:1-7`), configuration history (`app/persistence/sql/0001_canonical_plane.sql:1-51`), command records and results (`:53-100`), and both projection activation ledgers (`app/persistence/sql/0002_history_acquisition.sql:380-393`, `app/persistence/sql/0003_analytics_projection_activation.sql:1-30`, `app/persistence/sql/0005_analytics_projection_writer_capability.sql:9-20`) | Authoritative; required in every complete backup | `app/persistence/factory.py:66-67`; `app/persistence/sql/` |
| `projections.sqlite3` | The protocol-v2 Bridge read model: slot-scoped account generations, conversation summaries, message pages, per-message analysis, per-account analytics documents, LPG nodes and edges, the Bridge change log, and applied projection work | Non-authoritative; may be omitted, deleted, or rebuilt | `app/persistence/history.py:1803-1824`; `app/persistence/projection_sql/0001_read_models.sql:1-135` |
| `analytics-projections.sqlite3` | The analytics projection: store identity, publication epochs, per-account generation lifecycle, generation-scoped analytics documents, graph nodes and edges, partition statistics, graph algorithm results, the findings queue and independently published reports | Non-authoritative; may be omitted, deleted, or rebuilt | `app/analytics/database.py:62-84`; `app/analytics/sql/0003_opaque_graph_contract.sql:37-337` |

Both projection stores hold derived output; neither is the only copy of a fact needed for explanation, export, deletion, or recovery. The analytics store keys its rows by opaque account and node references rather than platform identifiers (`app/analytics/sql/0003_opaque_graph_contract.sql:74-78`, `:217-220`).

Runtime wiring is split. `canonical.sqlite3` and `projections.sqlite3` are opened once at import (`app/transport/manager.py:1417-1432`). The analytics store is opened lazily on first analytics use, and only under the SQLite canonical backend (`app/services/insights_service.py:111-123`); its readers are the `/api/v1/insights` routes (`app/api/endpoints/insights.py:32-33`).

### Bridge read model activation

`projections.sqlite3` uses the two-slot model of ADR 0010. Every read-model row carries `projection_slot`, constrained to 0 or 1 (`app/persistence/projection_sql/0001_read_models.sql:3`), and a build writes into the slot the active generation does not occupy (`app/persistence/history.py:2583-2589`). Visibility is resolved from canonical state: `account_heads.view_revision` (`app/persistence/sql/0002_history_acquisition.sql:21-27`) selects one activated row in `projection_activation_intents` (`app/persistence/sql/0002_history_acquisition.sql:380-393`), and a read returns rows only when the projection row matches that pointer exactly (`app/persistence/history.py:1838-1893`). The canonical intent converges after the projection transaction commits (`app/persistence/history.py:2031-2040`).

### Analytics projection activation

**The analytics projection does not use the two-slot model.** Its schema has no slot column. Visibility is resolved per account by generation status, under a scheduler-owned publication epoch, and is witnessed in `canonical.sqlite3`.

- Generations are identified by opaque `generation_id` and move monotonically through `building`, `validated`, `activation_pending`, `active`, and `retired` (`app/analytics/sql/0003_opaque_graph_contract.sql:72-171`). A partial unique index admits at most one `active` generation per account (`app/analytics/sql/0003_opaque_graph_contract.sql:173-174`). The number of stored generations is not fixed at two: a configured count of retired generations is retained for rollback and the remainder is deleted in bounded batches (`app/analytics/sqlite_projection_store.py:855-879`, `app/analytics/factory.py:42-43`).
- A publication epoch fences one scheduler's writes. Registration writes the canonical epoch first and mirrors it into the analytics store second; if the mirror fails, the canonical epoch is revoked in compensation, and publication requires the local mirror row to still be `open`, so an unmirrored epoch cannot publish (`app/analytics/sqlite_projection_store.py:404-441`, `:515-525`). Revocation is canonical-first for a separate reason: fencing canonical authority before the disposable store keeps a revoked epoch from becoming eligible for restart activation (`:443-455`). Epoch rows are append-only, transition only from `open` to `revoked`, and cannot be deleted (`app/persistence/sql/0005_analytics_projection_writer_capability.sql:22-41`).
- Publication reserves a canonical activation intent, moves the local generation to `activation_pending`, completes the canonical intent, and only then activates locally (`app/analytics/sqlite_projection_store.py:482-601`).
- Activation retires the previously active generation and promotes the pending one in a single analytics-store transaction, guarded by a compare-and-set against the expected previous generation and revision (`app/analytics/sqlite_projection_store.py:1034-1129`). No slot is reused.
- Every graph generation read starts from the local `active` row (`app/analytics/sqlite_projection_store.py:1294-1302`) and then applies the canonical witness as an additional requirement: a matching **completed** witness must still exist and canonical identity must be unchanged, or the store reports no active generation (`:1146-1180`). The witness is a veto over local state, not a source of truth; a completed witness alone never makes a generation readable.

### Why the two orderings differ

The two stores complete their canonical and local writes in opposite orders. One rule produces both: **the write that gates visibility goes last.**

For the Bridge read model the gate is canonical. A read resolves `account_heads.view_revision` to the one activated intent carrying that revision (`app/persistence/history.py:1838-1867`) and returns only the projection generation that pointer names (`:1870-1893`). The projection transaction therefore commits first and the canonical intent converges after it; until it does, the prior generation stays visible.

For the graph generation the gate is local. A read cannot report a generation active unless a local `status='active'` row exists, and the canonical witness only vetoes such a row. So the local write goes last, and the canonical witness must already be `completed` when it lands. The class invariant states this directly — the store exposes only generations backed by an exact completed canonical witness (`app/analytics/sqlite_projection_store.py:74`) — and the Bridge ordering cannot satisfy it, because a crash between a local activation commit and canonical completion would leave exactly an active row with no completed witness.

Startup reconciliation closes the window the inverted ordering does open. Opening the store runs it unconditionally (`app/analytics/sqlite_projection_store.py:112-113`, `:673-853`); it trusts no local `active` row on its own, retires any whose canonical witness is missing, uncompleted, or not an exact match, and cancels the orphaned reservation (`:686-718`). In the runtime the store is wrapped and constructed on first analytics use (`app/services/insights_service.py:111-123`, `app/analytics/resilient_projection_store.py:326-338`), and a read taken before the store is open fails closed rather than reading the file directly (`app/analytics/resilient_projection_store.py:255-257`). No read reaches an unreconciled store.

Step 6 of the ADR 0009 projection rebuild contract is therefore not superseded. It states the ordering for a store whose visibility gate is the canonical Bridge `view_revision` its own step 5 reserves, and it continues to govern that store. A store whose gate is local satisfies the same rule by inverting the order, so it falls outside that step rather than contradicting it.

### The two canonical activation ledgers

`canonical.sqlite3` holds both ledgers, and they are separate tables with separate semantics:

- `projection_activation_intents` for the Bridge read model, keyed by account and target canonical revision, with states `pending`, `activated`, and `superseded` (`app/persistence/sql/0002_history_acquisition.sql:380-393`).
- `analytics_projection_activation_intents`, `analytics_projection_witness_sequences`, and `analytics_projection_publication_epochs` for the analytics projection, with per-account monotonic witness sequences, at most one reserved intent per account, and terminal state transitions enforced by trigger (`app/persistence/sql/0003_analytics_projection_activation.sql:1-30`, `app/persistence/sql/0005_analytics_projection_writer_capability.sql:9-20`, `:106-114`).

The analytics activation repository is constructed over the canonical database and commits wholly inside it (`app/persistence/factory.py:86`, `app/persistence/projection_activation.py:389-396`). Build and publication ownership is fenced by process identity evidence — owner id, pid, process start time, instance nonce, and a digest of a per-process secret — recorded on both the local generation and the canonical intent (`app/analytics/ownership.py:17-60`, `app/persistence/sql/0005_analytics_projection_writer_capability.sql:56-76`).

### Deleting a store

- Deleting `auth.sqlite3` loses local authentication state; recovery requires re-enrollment on the same installation.
- Deleting `canonical.sqlite3` loses every fact not still held in Agent storage; only a complete backup restores it.
- Deleting `projections.sqlite3` rebuilds every Bridge read model from canonical records and forces a fresh `state.snapshot`. An account without pending work is rebuilt when it is opened or receives new messages. An unreadable or schema-drifted file is quarantined and recreated empty rather than failing startup (`app/persistence/history.py:2047-2070`). The quarantined file holds message content that nothing reads again, so it is removed with its `-wal` and `-shm` once the new file is open. Desktop maintenance leaves only a file with unreadable pages to this path and refuses a drifted schema first ([startup storage](../operations/desktop-startup-storage.md)).
- Deleting `analytics-projections.sqlite3` loses every built generation and cached graph result. Startup cancels any canonical intent whose generation is no longer present (`app/analytics/sqlite_projection_store.py:845-849`), graph reads report no active generation until a rebuild publishes one, and the new generation receives a fresh witness sequence; canonical witness sequences never decrease. An unreadable file is quarantined, recreated and removed the same way (`app/analytics/resilient_projection_store.py:672-700`).

### Scope of this decision

This ADR supersedes three statements, and only for the question of which database holds which derived output and how each projection store resolves its visible generation:

- the "three local SQLite files" count in the ADR 0009 decision-outcome headline, which becomes four. The rest of that headline is unchanged: one loopback-only Brain process serving the compiled Bridge, one MV3 Agent, and in-process post-commit event distribution;
- the `projections.sqlite3` row of the SQLite authority table in ADR 0009, replaced by the four rows above; and
- the sentence in ADR 0010 assigning analytics, NLP, and LPG output to `projections.sqlite3`, narrowed so that the Bridge read model's analytics and LPG rows remain in `projections.sqlite3` while the analytics projection and its graph live in `analytics-projections.sqlite3`.

The `auth.sqlite3` and `canonical.sqlite3` rows above restate their ADR 0009 contents with the tables the runtime creates. Neither row's authority classification changes, and no statement in ADR 0009 that depends on either classification is affected.

Everything else in both ADRs remains in force. ADR 0009 continues to govern process topology, the local UI origin, loopback exposure, canonical and authentication authority, cross-file transaction rules, migration and integrity refusal, the projection rebuild contract, in-process event distribution, export, backup, update, and rollback. ADR 0010 continues to govern acquisition ownership, account isolation, canonical identity, deterministic merge, atomic page ingestion, coverage evidence, bounded snapshot repair, canonical persistence, message paging, and bounded Bridge state.

The rebuild contract's activation step is included in what remains in force. It is stated for a store whose visibility gate is the canonical Bridge revision; the analytics store's gate is local, which places its inverted ordering outside that step rather than in conflict with it.

ADR 0010's two-slot rule is read here as scoped to the store its own paragraph names, `projections.sqlite3`, and it continues to govern that store unchanged. The analytics projection is a store ADR 0010 does not describe, so the activation model stated above is added rather than substituted; it does not weaken the two-slot rule anywhere the two-slot rule applies.

This decision places derived output. It does not rule on whether any derived result is authoritative, and it does not change the ADR 0009 rule that canonical records are sufficient to rebuild both projection stores. A later decision may narrow the same ADR 0010 sentence again on the separate question of which results are authoritative.

Encryption of all four files is decided by ADR 0019 and is not restated here.

### Saved findings

The encrypted canonical store owns the saved selection, authorized contributions and outstanding changes. The analytics store owns disposable work and report rows. A report has its own publication ID, revision and source cut. Its reader checks the selected account and profile, paired store history, safety revision, publication completeness, expiry and current authority as described in ADR 0057. The graph activation witness and the Bridge slot have no role in this read.

On replacement or loss of the analytics store, rebuild from the surviving canonical selection and eligible contributions. An acknowledgement for a different analytics store cannot establish readiness. Losing the derived file does not grant permission to rerun a model.

### 2026-12-18 Analytics publication during ingestion

This amendment replaces the unchanged canonical identity requirement above for analytics reads and publication. It also narrows the source proof rules of ADRs 0029 and 0036 and supersedes the pending question refusal in ADR 0039. The two-slot read model and the scheduler's test for whether more work is due keep their current rules.

A build reads one canonical snapshot. Its revision and digest identify that snapshot throughout staging, reservation, completion and activation. A signed snapshot proof can admit a later head when only arrivals intervene. Each gate checks the store history and removal fences. A deletion during a build prevents that account generation from publishing. A changed window requires a new build. The scheduler finishes eligible work and then builds the newest requested revision.

Summary, saved metrics and questions select a completed, witnessed generation at open and report its source revision. Findings pin the requested report publication and its source revision. Appends and pending work alone do not invalidate a read. Each result uses only its selected facts. Question counts follow the selected conversation or account. The original account expiry still applies.

The service checks authority, selection, store history, witness where applicable, removals and expiry during the read. Closing checks use a fresh view of the selected publication. For a question, the service checks the selected generation is still active after the closing witness and removal checks. A retirement or purge visible at the closing check invalidates the selection. These checks do not cover the interval between service completion and delivery of the response. After learning of a revision change, the client keeps displayed question sources visible until the next check completes, at most one recheck round trip, and hides affected text immediately on a directly observed deletion. Existing read limits and response checks apply. Failure or rebuild admission cannot clear other readers' evidence.

A newer removal blocks the affected conversation and account aggregates until a replacement excludes it. Use the question scope for its findings. When the record lacks a filter field, check the enclosing recorded scope. Deletion sequence and canonical revision are independent. Compare each with its own captured value. Changed conversation records also cover purged sources.

Ordinary ingestion rejects conflicting text. After a direct edit, counts, shares and topics can lag until the next publication, as they can after an append. A source excerpt, displayed spelling, supporting message or preview must match the exact version behind the fact when read. Omit or refuse a mismatched quotation. Validate displayed spellings even when their sources fall outside the evidence page. Bind quotations to their publication. Later arrivals do not occupy places in a saved conversation neighborhood. Check the selected messages against their original versions before displaying them. Current canonical content cannot supplement an older answer.

The analytics store keeps classifications, coverage and source bindings with the generation's existing analysis blocks. Report metadata carries the source fence. No canonical change record or queue acknowledgement establishes a message version.

### 2026-12-19 Message versions within analytics publications

This amendment replaces the block selection in the preceding amendment. The generation, completed witness, read fences, startup verification and retention rules still apply. The generation binds the canonical snapshot and immutable account summary. Conversation metrics and coverage belong to separately versioned rows. A message owns its mentions, lookup routes, classification and evidence binding. The concept dictionary is shared by reference. No message text is copied.

Migration 0046 retires the old built-in selections. They lack the winning stream coordinates needed to reproduce historical order. The next publication rebuilds from canonical history. Caller-owned graph records and independently published findings retain their existing lifecycles. Earlier backups are still verified against their original representation.

The physical key uses the account and conversation references, exact UTC time and message ID. Keep the winning stream epoch, winning source sequence and final ID tie breaker that were observed at publication. The conversation key preserves canonical iteration order. Reconstruct source positions from signed differences. The stored timestamp order can differ from chronological order within a second. A move replaces the relationships at both ends. The reply delay starts at the last inbound message before the reply. Count delay observations by base-64 prefix in microseconds, including the full supported datetime range. Read both middle ranks. Preserve the existing order and rounding of floating point operations.

Publication sequence numbers are local to the analytics store. A reader uses its generation's selection for every query. A committed interval includes its start and excludes its end. Only a candidate sees its own empty intervals and proposed closures over its base. The writer verifies the resulting selection as described below. Activation checks the witness and expected predecessor, then closes and opens the changed intervals in the transaction that changes the active generation. A partial unique index admits one open version per key. A failed transaction leaves the previous selection intact.

Deleting a generation releases its pending rows. Collect a version when the last publication or unfinished candidate whose basis falls in its interval leaves. This includes open intervals when expiry replaces a publication with an empty generation. A removal fence excludes superseded rollback copies. Evidence still requires the exact source version. A missing proof, damaged selection or changed store cannot authorize reuse.

### 2026-12-19 Verification across message versions

A writer may reuse one process-local proof for the active selection. It must still match the completed canonical witness, open file, generation binding, schema, guard definitions and content stamp. Check the change record on the pinned canonical snapshot, including the account scope, restore incarnation and deletion fence. The source still supplies the exact canonical digest. A missing proof, changed configuration, uncertain interval or disagreement requires full verification. The graph record budget still applies. No proof survives a restart.

The verifier retains its own checked message values and exact input bindings from the selected rows, including evidence locators. It never uses the builder's retained values to prove the next generation. A child shares untouched tuples and replaces changed tuples without modifying its parent. Discard these values with the proof.

Read proposed closures and private intervals from the database independently of the write plan. Require the current basis and open targets, reject duplicate keys and exclude every time at or before the cutoff. With a zero basis, require closures for every open row before activation can expose them. Reconstruct changed selections in analytical order, including signed ordinal differences. Check the routes, mentions, participant timeline, adjacent links, delay ranks, metrics and ordered digest components. Compare both sides of each adjacency change after cancelling identical stored replacements. Count each shared graph identity once until its last reference leaves. Rehash affected graph segments and check the account totals, provenance, graph and projection against the stored headers. Intact guards keep all carried intervals immutable. Collection can release only intervals that no remaining basis selects.

The lease heartbeat continues while the writer verifies a read snapshot. The terminal transaction renews ownership and compares the generation and content stamp again. If the proof no longer applies, verify in full under the write lock. Activation still requires a single-use receipt or a fresh check and the completed canonical witness. Graph reads never insert or delete algorithm results. Readers validate earlier stored results against the selected generation and compute a miss on the bounded graph within the original deadline.

After a full startup verification, save the same file-bound receipt used at publication only while the checked selection, witness, retention and file binding still hold. A missing or damaged receipt, a different file or an invalid guard still requires the full startup check.

### 2026-12-19 Inbox storage

This amendment narrows the `projections.sqlite3` row and the clarification of ADR 0010 above. Migration `0004_retire_inbox_graph.sql` removes the per-message analysis table and the graph nodes and edges. The store keeps account generations, conversation summaries, message pages, account analytics, the change log and applied work. Messages still report `unknown` sentiment.

The two slots, canonical activation, deletion acknowledgements and restore rules stay the same. The separate analytics store is unchanged.

### 2026-12-19 Summary windows

The active analytics publication owns Summary through its conversation metric intervals. Each replacement includes UTC buckets for sentiment, confidence, topics and reply runs. A bucket records the time and direction at both ends so the reader can join runs or complete a reply across a boundary. Removing the interval removes its contribution. The full check recomputes all buckets from selected messages. The transition verifier checks each changed conversation from its own selected observations. It carries the verified, immutable intervals for the remaining conversations.

A candidate's publication sequence must exceed the basis from which it selects rows. Full and transition verification check this before accepting the candidate. Activation checks the old basis again as it seals the publication. It commits the new intervals and receipt together.

A Summary read uses the receipt for the active file and generation. If a startup receipt write fails, startup retries once. The completed verification in the same process also authorizes reads of that exact unchanged selection. No read writes a receipt. A restart without a usable receipt still requires full verification. The reader rechecks the active generation, witness, retention cutoff and deletion barriers before returning.

Guard triggers protect active rows. The trigger catalog digest and schema version bind those guards. Private intervals and collection may advance the store epoch without changing the active selection. This relies on product writers never resetting the schema version. As on main, only a full check detects a direct edit that removes a guard, changes rows, restores the guard and resets the schema version.

The full insights response includes conversation metrics and provenance. Message enrichments remain in the stored projection. Window calculations use exact sums, integer microseconds and one rounding step at display precision. Read work depends on the number of conversations, occupied minutes per conversation and messages in partial edge minutes and the topic midpoint second. Even a full-window read can inspect messages in that second to resolve fractional timestamps.

### 2026-12-19 Full verification in message order

Full verification still runs on first use after a copy, upgrade or loss of a usable receipt. The verifier derives the selection digest from the same ordered message rows it independently decodes. Each stored metric must identify its own conversation. Reading the metric document leaves the Summary buckets for the independent check of that conversation.

Within a bounded batch the verifier reads mentions and lookup routes together only for consecutive physical row IDs returned by the selected message cursor. A gap or a change of order ends the range. Each route must match its expected message, family, selector and prefix. No route may remain at the end of the range.

The verifier checks each distinct conversation's nonempty message stream, every adjacent pair and every rank row. It checks participant timelines separately. These sets are disjoint, so comparing their sizes with the selected table counts also detects any row outside the checked conversations. The startup integrity and foreign key checks, receipt binding and publication rules stay unchanged.

### 2026-12-19 Building from a verified publication

Canonical migration 0035 adds the address of the changed message to the existing conversation stamp. An empty address still represents the scope itself. The pending marker, revision and epoch follow the same commit, reset and restore rules. A move records both addresses. An address only locates a row within the pinned account and chat. It carries no text or message ID. A message barrier and its purge can share a stamp. Removing an entire chat covers its departing ordinary messages. Imported rows still receive their own stamps. Readers of conversation scopes continue to see a set.

Since canonical migration 0045 the messages file retires old addresses as it advances its own revision marks. [ADR 0061](0061-analysis-rows-that-follow-the-messages.md) defines the retained history. Publication and withdrawal leave it untouched. The builder checks both the witness sequence and the parent revision mark in its pinned snapshot. If the sequence has advanced or the parent has fallen outside the retained history, it reads the complete inputs. Older publication checks use the conversation stamps.

The builder combines those locations with conversations whose messages cross the cutoff and changes in acquisition coverage. It reads current evidence, immediate ordering neighbours and declared analyzer context. It replaces the affected conversation contributions, participant bridges and graph records in a private copy of the verifier's proof. The verifier derives its own selection from the witnessed parent, actual closures and private SQL rows. A schema or lineage gap, lost proof or uncertain selection takes the complete path.

In graph revision v1 the canonical identity, ordinal and edge sequence remain part of the result. A gap in visible positions can require reading ordered addresses. Dense position changes require hashing the affected suffix. The ordered digests, conversation Summary and rounded means still need ordered passes over retained values. Reusing the proof avoids loading unrelated conversations from storage.

A startup receipt authorizes only the same file, witnessed generation and content stamp. The first update can reconstruct missing in-memory state from that exact selection and compare its selection, graph and projection digests. A full startup check already supplies that state. Publication, expiry and read authorization remain separate.

### 2026-12-19 Message order without dense positions

Graph revision v2 retains the UTC instant, winning stream epoch, winning source sequence and message ID in each version. The canonical snapshot and its digest still include the source ordinal. Derived enrichments and message nodes omit it. Message edges have no sequence value. The ordered enrichment list and directed PRECEDES links preserve the order, including ties. An insertion, removal or move repairs the old and new adjacencies. Conversation timelines still use the conversation start and reference. The reader decodes v1 positions for earlier pinned publications. The old signed skip column is zero in v2. A revision or configuration mismatch prevents reuse and requires a complete build.

The ordered input and enrichment digests in v2 each hash the concatenation of fixed-width SHA-256 digests of the individual records. A full check derives every record. For a long conversation the active proof keeps these digests, the source locations, Summary minutes and contributions to the ordered sums and delay statistics. A point update reuses the verified runs on either side of a cut. It rebuilds affected minutes and preserves the order of floating-point addition. Short selections and analyzers that require context can use the complete conversation path. The verifier obtains its own cuts from SQL closures and private inserts and checks the new order, links, ranks, totals, Summary and digests against the proposed publication. No candidate can install its work as the parent proof.

This removes suffix changes to graph records and prefix scans on point reads. Copying in-memory runs, folding ordered sums and hashes, rehashing affected graph segments and assembling the conversation headers can still cost more for a larger account. Receipt checks and the first write after a restart follow the same rules as before.

### 2026-12-24 Analysis rows without activation

ADR 0061 adds a row per analyzed message to the analytics store, with sums that change with each row. These rows follow the canonical revisions. They have no generation, publication epoch or witness, and a reader compares positions instead. The rules for generations stay in force until their last reader has moved to the rows. The step that removes the generations replaces the section on analytics projection activation.

### 2026-12-27 Summary during cleanup

After a removal commits, the Summary may answer from current analysis rows while cleanup continues in other stores. [ADR 0061](0061-analysis-rows-that-follow-the-messages.md) defines the checks. The rules for generations, saved data, questions, findings and deletion acknowledgements stay in force.

## Consequences

### Positive

- The authority table matches the files the runtime creates, so backup, deletion, and recovery reasoning covers every store.
- Each projection store states how a reader resolves its visible generation, so neither store's visibility is inferred from the other's.
- Keeping the stores separate lets the analytics generation lifecycle change without a migration to the Bridge read model, and the reverse.
- The analytics projection cannot serve a generation that canonical state does not witness as completed.
- One rule covers both activation models — the write that gates visibility goes last — so a further store's ordering follows from where its visibility gate lives rather than from precedent.

### Negative

- Four SQLite files need coordinated backup and continued avoidance of cross-file atomic assumptions.
- Two activation models must both be understood to reason about what a reader sees.
- The two stores complete their canonical and local writes in opposite orders. A reader who knows only one store's ordering will infer the wrong one for the other unless the gate rule is carried with it.
- Two rebuildable stores can be stale independently, and readiness reporting must distinguish them.

## Confirmation

- Configuration tests find four distinct database paths and reject a configuration that points two stores at one file.
- Startup tests confirm the analytics store opens under its own migration catalog and refuses a file carrying the Bridge read-model schema.
- Schema tests confirm that no analytics-store table carries a slot column and that at most one generation per account is `active`.
- Activation tests confirm that a generation with no completed canonical witness is never readable, that a revoked publication epoch prevents activation, and that restart after each publication step converges without a third generation becoming visible.
- The alternative ordering is excluded adversarially rather than merely unused. `test_active_before_canonical_completion_is_retired_and_reservation_cancelled` (`tests/test_sqlite_projection_store.py:691-746`) fabricates it directly — a local `active` row whose canonical intent is still only reserved — and asserts that reopening the store retires the generation, cancels the reservation, and leaves no active generation to read.
- Deletion tests delete each projection file independently and confirm that reads report an unavailable projection, that canonical records rebuild it, and that canonical witness sequences do not decrease.
- Backup tests confirm that a restored canonical file and a restored analytics store agree on completed witnesses before either becomes readable.

## Related

- [ADR 0009: Use a local-first runtime and persistence boundary](0009-local-first-topology-and-persistence.md)
- [ADR 0010: Use bounded account-scoped history acquisition](0010-signer-history-acquisition-and-bounded-state.md)
- [ADR 0012: Define internal Brain boundaries](0012-brain-internal-boundaries.md)
- [ADR 0013: Define conversational-analytics scope](0013-conversational-analytics-scope.md)
- [ADR 0019: Encrypt local Brain persistence with device-bound keys](0019-encrypted-local-persistence.md)
