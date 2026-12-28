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
- Amended: 2026-12-28 (replace analytics activation with position checks, ADR 0061).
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

Keep four local SQLite files. The Bridge activates its read model by slot. Analytics readers compare the positions of two snapshots as described in [ADR 0061](0061-analysis-rows-that-follow-the-messages.md).

### File layout and authority

Mutable data continues to live in the platform-native per-user application-data directory.

| File | Authority and contents | Backup and rebuild status | Schema and wiring |
| --- | --- | --- | --- |
| `auth.sqlite3` | Local authentication and local provisioning state: WebAuthn enrollments (`app/persistence/auth_sql/0001_local_authentication.sql:27-37`), Bridge sessions and their CSRF digest (`:61-79`), challenges (`:81-122`), Agent pairings (`:39-59`), runtime tickets (`:124-159`), the `consumed_at`/`invalidated_at` tombstone columns that retire a spent challenge or ticket in place and drop it from the live-lookup indexes (`:103-104`, `:139-140`, `:174-179`), revocation state and bindings (`:1-8`, `:161-172`), verified grant references (`:10-25`), the installation key reference (`app/persistence/auth_sql/0002_installation_key_reference.sql:1-18`), the authorization epoch (`app/persistence/auth_sql/0003_authorization_epoch.sql:1-4`), provisioning candidates (`app/persistence/auth_sql/0006_provisioning_state.sql:1-11`), authorized account bindings (`app/persistence/auth_sql/0007_authorized_account_bindings.sql:1-22`), claim submissions (`app/persistence/auth_sql/0008_claim_submissions.sql:1-16`), the onboarding progress outbox (`app/persistence/auth_sql/0009_onboarding_progress_outbox.sql:1-31`), and this file's `schema_migrations` ledger of applied version, name, checksum, and timestamp, written by the shared migration runner rather than by any catalog file (`app/persistence/migrations.py:212-222`, `:309-311`) | Authoritative; required for same-installation authentication recovery | `app/persistence/auth.py:609-618`; `app/persistence/auth_sql/` |
| `canonical.sqlite3` | Accepted raw ingest (`app/persistence/sql/0002_history_acquisition.sql:296-312`), source stream identities and ingest checkpoints (`:1-19`), stream epochs (`:29-37`), deduplication evidence: per-event fingerprints under a unique source sequence (`:304`, `:307-308`), per-entity content hashes (`:226`, `:244`), and a material-conflict unique index (`:284-294`), snapshot staging and committed-snapshot records (`:39-64`, `:66-85`, `:87-120`, `:122-156`, `:193-217`, `:314-328`), account chats and messages (`:219-253`), tombstones (`:259-269`), conflicts (`:271-282`), coverage state (`:330-364`), durable projection work (`:366-375`), the Bridge revision allocator (`:21-27`), launcher handoffs (`:398-403`, `app/persistence/sql/0006_launcher_session_handoff.sql:1-7`), configuration history (`app/persistence/sql/0001_canonical_plane.sql:1-51`), command records and results (`:53-100`), the Bridge activation ledger and the change history for analysis | Authoritative. Required in every complete backup | `app/persistence/sql/` |
| `projections.sqlite3` | Bridge account slots, conversation summaries, message pages, change log and applied work | Rebuildable | `app/persistence/projection_sql/` |
| `analytics-projections.sqlite3` | Store identity, message analysis, running totals, findings work and reports | Rebuildable from eligible source records | `app/analytics/sql/` |

The analytics store uses opaque account, chat and participant references. A message row keeps the original message ID as the last ordering key when its time and stream coordinates tie. The ID stays in encrypted storage. Public results and graph exports use opaque references.

The analytics runtime opens its store on demand. The temporary backend uses the same storage code in a temporary directory.

### Bridge read model activation

`projections.sqlite3` uses the two-slot model of ADR 0010. Every read-model row carries `projection_slot`, constrained to 0 or 1 (`app/persistence/projection_sql/0001_read_models.sql:3`), and a build writes into the slot the active generation does not occupy (`app/persistence/history.py:2583-2589`). Visibility is resolved from canonical state: `account_heads.view_revision` (`app/persistence/sql/0002_history_acquisition.sql:21-27`) selects one activated row in `projection_activation_intents` (`app/persistence/sql/0002_history_acquisition.sql:380-393`), and a read returns rows only when the projection row matches that pointer exactly (`app/persistence/history.py:1838-1893`). The canonical intent converges after the projection transaction commits (`app/persistence/history.py:2031-2040`).

### Reading analytics

Each message update commits its change record with the messages. The follower writes analysis and its position together in the analytics file. A reader checks the epoch, revision and revision mark and observes the removal barrier. An interrupted update can delay a read. It cannot authorize an answer from a previous history.

There is no analytics activation ledger. The Bridge still uses `projection_activation_intents` and the ordering in ADR 0009. Findings have their own checks below.

### Restoring analysis

Pair a current analysis backup with the source by checking each saved position against the canonical head. A legacy backup with active generations cannot establish that match after canonical migration 0046. The current source has no generation witnesses. Check the owner of retained reports, queue entries and saved choices separately, even when the analysis has no positions yet. Use the original source identity for this check, before the restore starts a new history. If the owner cannot be established, leave out the analysis backup and keep the canonical choices.

A standalone restore checks the backup manifest, ledger, integrity, capacity and store identity on a separate copy. It upgrades that copy before it can replace the store. Legacy graphs are discarded without trying to recover their results. The restored store also drops calculated message rows and positions. The follower reads the restored source again. This keeps old message locations out of a different history.

### Deleting a store

- Deleting `auth.sqlite3` loses local authentication state; recovery requires re-enrollment on the same installation.
- Deleting `canonical.sqlite3` loses every fact not still held in Agent storage; only a complete backup restores it.
- Deleting `projections.sqlite3` rebuilds every Bridge read model from canonical records and forces a fresh `state.snapshot`. An account without pending work is rebuilt when it is opened or receives new messages. An unreadable or schema-drifted file is quarantined and recreated empty rather than failing startup (`app/persistence/history.py:2047-2070`). The quarantined file holds message content that nothing reads again, so it is removed with its `-wal` and `-shm` once the new file is open. Desktop maintenance leaves only a file with unreadable pages to this path and refuses a drifted schema first ([startup storage](../operations/desktop-startup-storage.md)).
- Deleting `analytics-projections.sqlite3` loses analysis rows and derived reports. Recovery checks the replacement file and rebuilds from eligible records. The saved selection and contributions stay in the canonical file.

### Scope of this decision

This decision changes the following parts of ADRs 0009 and 0010.

- the "three local SQLite files" count in the ADR 0009 decision-outcome headline, which becomes four. The rest of that headline is unchanged: one loopback-only Brain process serving the compiled Bridge, one MV3 Agent, and in-process post-commit event distribution;
- the `projections.sqlite3` row of the SQLite authority table in ADR 0009, replaced by the four rows above; and
- the placement of analysis output in ADR 0010. The Bridge stores its read model separately from message analysis and findings.

The `auth.sqlite3` and `canonical.sqlite3` rows above restate their ADR 0009 contents with the tables the runtime creates. Neither row's authority classification changes, and no statement in ADR 0009 that depends on either classification is affected.

Everything else in both ADRs remains in force. ADR 0009 continues to govern process topology, the local UI origin, loopback exposure, canonical and authentication authority, cross-file transaction rules, migration and integrity refusal, the projection rebuild contract, in-process event distribution, export, backup, update, and rollback. ADR 0010 continues to govern acquisition ownership, account isolation, canonical identity, deterministic merge, atomic page ingestion, coverage evidence, bounded snapshot repair, canonical persistence, message paging, and bounded Bridge state.

The activation step in ADR 0009 and the two-slot rule in ADR 0010 still govern the Bridge.

This decision places derived output. It does not rule on whether any derived result is authoritative, and it does not change the ADR 0009 rule that canonical records are sufficient to rebuild both projection stores. A later decision may narrow the same ADR 0010 sentence again on the separate question of which results are authoritative.

Encryption of all four files is decided by ADR 0019 and is not restated here.

### Saved findings

The encrypted canonical store owns the saved selection, authorized contributions and outstanding changes. The analytics store owns disposable work and report rows. A report has its own publication ID, revision and source cut. Its reader checks the selected account and profile, paired store history, safety revision, publication completeness, expiry and current authority as described in ADR 0057. The Bridge slot has no role in this read.

On replacement or loss of the analytics store, rebuild from the surviving canonical selection and eligible contributions. An acknowledgement for a different analytics store cannot establish readiness. Losing the derived file does not grant permission to rerun a model.

## Earlier amendments

The amendments below record the transition. ADR 0061 supersedes their rules about publishing, checking and reusing analytics generations. The inbox and independent findings keep their own rules.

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
- Each reader can tell whether its own data is ready. A slow analysis update does not hold the Bridge slot open.
- The analysis file can recover independently. No analytics publication has to write back to the messages file.

### Negative

- Four SQLite files need coordinated backup and continued avoidance of cross-file atomic assumptions.
- Each analytics read has to compare two snapshots. Catching up or retiring rows can delay an answer.
- Two rebuildable stores can be stale independently, and readiness reporting must distinguish them.

## Confirmation

- Configuration tests find four distinct database paths and reject a configuration that points two stores at one file.
- Startup tests confirm the analytics store opens under its own migration catalog and refuses a file carrying the Bridge read-model schema.
- Ordering tests use identical timestamps and stream positions with message IDs in the opposite order to the row numbers.
- Restore and removal tests cover diverging histories, file replacement, expiry, interrupted updates and saved findings.
- Deletion tests delete each projection file independently and confirm that reads report an unavailable projection, that canonical records rebuild it, and that the inbox retains its own activation records.
- Upgrade tests check the migration ledger and preservation of independent data.

## Related

- [ADR 0009: Use a local-first runtime and persistence boundary](0009-local-first-topology-and-persistence.md)
- [ADR 0010: Use bounded account-scoped history acquisition](0010-signer-history-acquisition-and-bounded-state.md)
- [ADR 0012: Define internal Brain boundaries](0012-brain-internal-boundaries.md)
- [ADR 0013: Define conversational-analytics scope](0013-conversational-analytics-scope.md)
- [ADR 0019: Encrypt local Brain persistence with device-bound keys](0019-encrypted-local-persistence.md)
