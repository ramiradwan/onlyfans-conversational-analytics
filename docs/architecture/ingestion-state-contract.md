<!-- CODE-VERIFY: app/protocol/payloads.py app/protocol/common.py app/transport/ingestion.py app/transport/manager.py app/persistence/history.py app/persistence/store_writer.py extension/transport/read-only-durable-outbox.mts extension/transport/entity-merge.mts extension/transport/read-only-indexeddb-ingestion-storage.mts extension/transport/read-only-agent-websocket.mts -->

# Ingestion state contract

This contract defines canonical ingestion and durable Agent delivery. It covers transitions, reference models, oracle checks, persistent-backend qualification requirements, and CI profiles. The `CODE-VERIFY` header identifies primary implementation sources.

## 1. Operating context and authority boundaries

Ingestion crosses two local runtime components:

1. **Agent (`extension/`):** Captures consented observations, stores an account-scoped IndexedDB outbox, assigns source sequences, stages snapshots, and tracks acknowledgements.
2. **Brain (`app/`):** Admits and fences sessions, commits through `HistoryRepository`, and exposes canonical reads through `HistoryAnalyticsSource`.

In-memory sequencing in `app/transport/ingestion.py` provides a copy-on-write model used in selected unit tests. The authoritative commit point for all acknowledged source effects is `HistoryRepository`.

Agent encrypted partition names hash the authenticated Brain installation ID and
creator account ID together. The installation ID comes from the admitted Noise
channel, matching the installation master that supplies the account encryption
root. Re-pairing the same installation/account retains its partition; a different
installation opens a separate partition without reading, deleting or migrating
the prior one. Runtime binding fingerprints use the same scope, so credential
rotation retains work while an installation change fences the previous runtime.

## 2. Ingestion state transition catalogue

Catalogue classifications are `normative behavior`, `implementation detail`, `existing regression evidence`, and `measurement/calibration input`. Each entry states its input, precondition, result, mutations, retry behavior, restart behavior, and protected invariant.

The delivery reader replaces unpaired UTF-16 surrogates with U+FFFD throughout the incoming record. Only chat `updated_at` and message `sent_at` accept a complete UTC timestamp in year 0 and use the start of year 1. Protocol and identity checks still apply.

When a refusal blocks subsequent deliveries on the current Agent connection, Brain sets the account's `incomplete` flag. The next completed check clears it. This starts no extra check. Retryable gaps, stale leases, a requested coverage repair and a forced reconnect for a lost upload leave the flag alone.

### 2.1 Stream admission and session fencing

#### Entry S01: Valid Agent handshake and session establishment
- **Classification:** `normative behavior`
- **Stimulus:** `agent.hello` payload with `delivery_contract="confirmed-baseline-v2"`, valid `auth_ticket`, `agent_installation_id`, `requested_creator_account_id`, `capabilities`, `agent_stream_id`, and `last_acknowledged_source_seq`.
- **Precondition:** Runtime activated; account authorized in `SQLiteAuthenticationStore`; valid grant present.
- **Expected disposition:** `accepted` (emits `agent.session`).
- **Expected state mutation:** Allocates transient `AgentLease` in `InMemoryTransportManager` with randomly generated `fencing_token` (`f"fence-{secrets.token_urlsafe(24)}"`), replaces any prior active lease for the creator account, and binds the socket to `(creator_account_id, connection_id)`. Inspects persistent checkpoints and pending snapshots to determine `resume_action` (`"resume"` or `"snapshot_required"`).
- **Expected non-mutation:** Canonical entities, committed events, checkpoints, and persistent stream registrations in `ingest_streams` or `stream_epochs` are not created or mutated by handshake alone (`HistoryRepository._ensure_stream` is not called during handshake).
- **Retryability:** `False` (handshake succeeds; subsequent frames proceed under the issued lease).
- **Persistent/restart expectation:** Lease is in-memory and transient; persistent checkpoints survive restarts.
- **Protected invariant:** Single active Agent lease per account; distinct random fencing token isolates socket ownership without monotonic counter assumptions.

#### Entry S02: Stale session fencing token on ingest frame
- **Classification:** `existing regression evidence`
- **Stimulus:** `ingest.delta` or `ingest.snapshot` presenting a fencing token that does not match the active `AgentLease.fencing_token`.
- **Precondition:** Live WebSocket connection where lease was superseded or token mismatched.
- **Expected disposition:** `rejected` with `code="stale_fence"`.
- **Expected state mutation:** Rejection frame `ingest.rejected` emitted with `code="stale_fence"` and `retryable=False` (`_invalid_ingest` defaults `retryable=False` and the `stale_fence` call does not override it); WebSocket connection receive loop remains open (handler returns `True` to transport loop), but a fresh handshake (`agent.hello`) and newly issued active lease are required to resume ingestion. Close code `4001` (`LEASE_EXPIRED_CLOSE_CODE`) is not invoked here (reserved for lease heartbeat expiration sweeper).
- **Expected non-mutation:** No mutation to `ingest_checkpoints`, `raw_ingest_events`, staging tables, canonical entities, or transport socket lifecycle.
- **Retryability:** `False` (for the rejected frame under the stale fence; Agent must re-handshake to acquire a new active lease and valid fencing token).
- **Persistent/restart expectation:** Persistent storage remains unchanged.
- **Protected invariant:** Single-writer fencing enforcement rejecting outdated tokens without unnecessary transport socket disruption.

#### Entry S03: Same-stream reconnect and lease replacement
- **Classification:** `normative behavior`
- **Stimulus:** `agent.hello` presenting an existing `StreamKey` (`agent_installation_id`, `agent_stream_id`) following process restart or connection drop.
- **Precondition:** Stream identity was previously used; connection dropped or superseded.
- **Expected disposition:** `accepted` (emits `agent.session` with `resume_action="resume"` if checkpoint exists (`checkpoint is not None`), no pending snapshot (`pending_snapshot is None`), and `last_acknowledged_source_seq <= checkpoint`; otherwise `"snapshot_required"`).
- **Expected state mutation:** Allocates a fresh transient `AgentLease` with a new random `fencing_token`, replacing any stale lease in `active_agents`. Persistent `stream_epochs` is NOT incremented upon reconnect; `HistoryRepository._ensure_stream` reuses the existing `stream_epoch` for an existing `StreamKey` when subsequent ingest transactions arrive.
- **Expected non-mutation:** Checkpoints, canonical revision, and existing stream epoch remain unchanged; `stream_epoch` is never incremented merely by reconnecting.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Stream resume checkpoint reflects the exact persistent value in `ingest_checkpoints`.
- **Protected invariant:** Lineage preservation across reconnects; epoch stability for established stream keys; epoch allocation occurs only upon first ingest transaction of a newly registered stream identity (`MAX(stream_epoch) + 1`).

### 2.2 Contiguous canonical deltas

#### Entry D01: Chat upsert with full record
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` where `change.type == "chat.upsert"`, `record_kind == "full"`, `source_seq == checkpoint + 1`.
- **Precondition:** Stream checkpoint established; `chat_id` not tombstoned in `entity_tombstones`.
- **Expected disposition:** `accepted`.
- **Expected state mutation:** Row inserted or updated in `account_chats` (`is_deleted=0`, updated `content_hash`, `winning_stream_epoch`, `winning_source_seq`, `upstream_updated_at`); `raw_ingest_events` appended; `ingest_checkpoints.checkpoint` advanced to `source_seq`; `account_heads.canonical_revision` incremented; `projection_work` queued (`work_kind='entity'`).
- **Expected non-mutation:** Unrelated chats and messages untouched; tombstoned entities remain tombstoned.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Changes committed within SQLite transaction; durable across restart.
- **Protected invariant:** Contiguous sequence progression; canonical entity convergence.

#### Entry D02: Chat upsert upgrading placeholder to full
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` where `change.type == "chat.upsert"`, incoming `record_kind == "full"`, existing record has `record_kind == "placeholder"`.
- **Precondition:** Placeholder exists in `account_chats` with matching `chat_id` and `is_deleted=0`.
- **Expected disposition:** `accepted`.
- **Expected state mutation:** `account_chats` record upgraded to `full` with populated `platform_user_id` and `upstream_updated_at`; checkpoint advanced; canonical revision incremented.
- **Expected non-mutation:** Chat ID and child messages preserved.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Upgraded record survives reopen.
- **Protected invariant:** Placeholder promotion monotonic lattice.

#### Entry D03: Chat upsert redundant placeholder ignored over full
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` where `change.type == "chat.upsert"`, incoming `record_kind == "placeholder"`, existing record has `record_kind == "full"`.
- **Precondition:** Full chat already committed in `account_chats`.
- **Expected disposition:** `accepted` (at sequence level).
- **Expected state mutation:** `raw_ingest_events` appended; checkpoint advanced to `source_seq`.
- **Expected non-mutation:** `account_chats` row NOT overwritten; remains `record_kind == "full"`; canonical revision does NOT increment (`changed == False`).
- **Retryability:** `False`.
- **Persistent/restart expectation:** Full record retained in persistent database.
- **Protected invariant:** Informational monotonicity; placeholders cannot downgrade full records.

#### Entry D04: Chat upsert upstream timestamp progression
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` full chat with `upstream_updated_at > existing.upstream_updated_at`.
- **Precondition:** Existing full chat in `account_chats`; identical `platform_user_id`.
- **Expected disposition:** `accepted`.
- **Expected state mutation:** `account_chats` updated with new content and timestamp; canonical revision incremented; checkpoint advanced.
- **Expected non-mutation:** Platform identity immutable.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Latest update persists.
- **Protected invariant:** Last-write-wins by upstream timestamp for mutable chat metadata.

#### Entry D05: Chat upsert stale upstream timestamp ignored
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` full chat with `upstream_updated_at < existing.upstream_updated_at`.
- **Precondition:** Existing full chat in `account_chats`.
- **Expected disposition:** `accepted` (sequence consumed).
- **Expected state mutation:** `raw_ingest_events` appended; checkpoint advanced.
- **Expected non-mutation:** `account_chats` row untouched; canonical revision unchanged.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Newer timestamp retained.
- **Protected invariant:** Stale observations cannot overwrite newer canonical chat metadata.

#### Entry D06: Message upsert with valid parent chat
- **Classification:** `existing regression evidence`
- **Stimulus:** `ingest.delta` where `change.type == "message.upsert"`, `source_seq == checkpoint + 1`.
- **Precondition:** Parent `chat_id` exists in `account_chats` with `is_deleted=0`; `message_id` not in `entity_tombstones`.
- **Expected disposition:** `accepted`.
- **Expected state mutation:** Row inserted in `account_messages` (`is_deleted=0`, `content_hash`, text, timestamps). Append a receipt without message text to `raw_ingest_events`, advance the checkpoint and canonical revision, and queue `projection_work`.
- **Expected non-mutation:** No modification of other messages or parent chat identity.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Message durably stored and queryable via `HistoryAnalyticsSource`.
- **Protected invariant:** Referential closure (parent chat mandatory); append-only message history.

#### Entry D07: Chat delete cascading tombstone
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` where `change.type == "chat.delete"`, `source_seq == checkpoint + 1`.
- **Precondition:** Valid stream checkpoint.
- **Expected disposition:** `accepted`.
- **Expected state mutation:** Row inserted in `entity_tombstones` (`entity_kind='chat'`); `account_chats.is_deleted=1`; message rows under `chat_id` removed from `account_messages` with a tombstone for each removed ID. Advance the checkpoint and canonical revision.
- **Expected non-mutation:** Other conversations remain intact. The chat tombstone persists.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Restart preserves the chat tombstone and the removal of its messages.
- **Protected invariant:** Deletion barrier; complete referential cascade of deletion.

#### Entry D08: Message delete individual tombstone
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` where `change.type == "message.delete"`, `source_seq == checkpoint + 1`.
- **Precondition:** If message exists canonically, `chat_id` matches canonical parent; parent chat exists.
- **Expected disposition:** `accepted`.
- **Expected state mutation:** Row inserted in `entity_tombstones` (`entity_kind='message'`); the message and its staged copies removed, dependent results invalidated; checkpoint advanced; canonical revision incremented.
- **Expected non-mutation:** Sibling messages and parent chat remain active (`is_deleted=0`).
- **Retryability:** `False`.
- **Persistent/restart expectation:** Tombstone persists.
- **Protected invariant:** Fine-grained deletion closure without parent destruction.

#### Entry D09: Coverage observed evidence
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` where `change.type == "coverage.observed"`.
- **Precondition:** Valid stream checkpoint; evidence conforms to `CoverageEvidence` union.
- **Expected disposition:** `accepted`.
- **Expected state mutation:** Update the generation, members or active coverage head according to the evidence. The active generation accepts late members and evidence after closing. A null `reconciled_through` withdraws that member's head evidence. A subsequent reconciliation restores it and clears any unread reason. Advance the checkpoint. If coverage changed, increment the canonical revision and remove readings that are no longer the current, the last complete or the newest one. One change removes whole readings up to 5,000 rows, and at least one.
- **Expected non-mutation:** Preserve chat and message content, the original cutoff and the closing time of a closed generation.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Coverage heads, membership and withdrawn evidence persist. Derive completeness from the current members on each read.
- **Protected invariant:** Historical acquisition coverage tracking; distinct provenance tracking.

### 2.3 Delta anomalies, invariants, and rejections

#### Entry A01: Exact duplicate delta replay
- **Classification:** `existing regression evidence`
- **Stimulus:** Retransmission of `ingest.delta` with identical `event_id`, `source_seq`, and payload content.
- **Precondition:** Event was previously accepted and committed in `raw_ingest_events`.
- **Expected disposition:** `duplicate`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Checkpoint, canonical revision, and entity tables remain completely unchanged.
- **Retryability:** `False` (idempotent success; already committed).
- **Persistent/restart expectation:** Replay after restart yields identical `duplicate` disposition.
- **Protected invariant:** Ingestion idempotency.

#### Entry A02: Event ID reuse with conflicting content
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` presenting an `event_id` already stored in `raw_ingest_events`, but with differing `source_seq` or differing `change` payload.
- **Precondition:** `event_id` exists in `raw_ingest_events`.
- **Expected disposition:** `rejected` with code `invariant_failed`.
- **Expected state mutation:** The current connection marks the check incomplete.
- **Expected non-mutation:** Checkpoint and canonical entities untouched.
- **Retryability:** `False`.
- **Persistent/restart expectation:** The original event remains authoritative.
- **Protected invariant:** Event identifier immutability.

#### Entry A03: Sequence number reuse with differing event ID
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` with `source_seq <= checkpoint` where `source_seq` was committed for a different `event_id`.
- **Precondition:** `source_seq` exists in `raw_ingest_events` under a different `event_id`.
- **Expected disposition:** `rejected` with code `invariant_failed`.
- **Expected state mutation:** The current connection marks the check incomplete.
- **Expected non-mutation:** Checkpoint unchanged.
- **Retryability:** `False`.
- **Persistent/restart expectation:** The original event retains its sequence number.
- **Protected invariant:** Source sequence uniqueness per stream.

#### Entry A04: Old sequence replay behind checkpoint
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` with `source_seq <= checkpoint` where `event_id` matches prior commit or was covered by an admitted snapshot.
- **Precondition:** Checkpoint > `source_seq`.
- **Expected disposition:** `duplicate`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Checkpoint and state unchanged.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Checkpoint remains at high-water mark.
- **Protected invariant:** Monotonic checkpoint non-regression.

#### Entry A05: Forward sequence gap
- **Classification:** `existing regression evidence`
- **Stimulus:** `ingest.delta` where `source_seq > checkpoint + 1`.
- **Precondition:** Current checkpoint is `N`, incoming sequence is `N + K` (K >= 2).
- **Expected disposition:** `gap` with code `sequence_gap`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Checkpoint stays at `N`; event not written to `raw_ingest_events`; no entity mutation.
- **Retryability:** `True` (Agent should fill gap and retry).
- **Persistent/restart expectation:** Checkpoint remains `N`.
- **Protected invariant:** Strictly contiguous log admission.

#### Entry A06: Missing snapshot on unstarted stream
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` with `source_seq = 1` before any snapshot has been committed on the stream.
- **Precondition:** `checkpoint` is `None`.
- **Expected disposition:** `gap` with code `sequence_gap`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Stream remains uninitialized.
- **Retryability:** `True` (Agent must perform initial snapshot before emitting deltas).
- **Persistent/restart expectation:** No delta admitted without snapshot baseline.
- **Protected invariant:** Baseline snapshot prerequisite for delta streaming.

#### Entry A07: A saved message arrives with different content
- **Classification:** `existing regression evidence`
- **Stimulus:** `ingest.delta` with `message.upsert` for a stored message ID and a different text, sender, sent time or direction.
- **Precondition:** The live message belongs to the same account and chat.
- **Expected disposition:** `accepted`. A conflicting chat still raises an invariant violation and leaves the checkpoint unchanged.
- **Expected state mutation:** Advance the checkpoint and record `stored_version_kept` once for the message in `entity_conflicts`. Replace the raw event body with a marker.
- **Expected non-mutation:** Keep the saved text, sender, sent time, direction, event kind and observations unchanged.
- **Retryability:** `False`.
- **Persistent/restart expectation:** The saved version and its mark survive restart. Repeating the delivery cannot duplicate the mark.
- **Protected invariant:** Keep the first saved version without blocking later messages.

#### Entry A08: Chat platform identity conflict
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` with `chat.upsert` where `chat_id` exists in `account_chats`, but incoming `platform_user_id` differs from canonical `platform_user_id` (both non-null).
- **Precondition:** Existing chat has non-null `platform_user_id != incoming.platform_user_id`.
- **Expected disposition:** Exception `InvariantViolation("chat platform identity conflicts with canonical identity")`.
- **Expected state mutation:** Transaction rolls back; conflict recorded in `entity_conflicts`.
- **Expected non-mutation:** Checkpoint does not advance; canonical chat row unchanged.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Rollback preserves identity integrity.
- **Protected invariant:** Invariant pairing between chat ID and platform user identity.

#### Entry A09: Chat display name changes at the same activity time
- **Classification:** `normative behavior`
- **Stimulus:** A full chat arrives in a delta or snapshot with a different display name and the same upstream activity time.
- **Precondition:** The stored full chat is live and has the same chat ID and platform user ID.
- **Expected disposition:** `accepted`.
- **Expected state mutation:** Record the delivery and advance the checkpoint.
- **Expected non-mutation:** The name change alone leaves the canonical chat and revision unchanged.
- **Retryability:** `False`.
- **Persistent/restart expectation:** The saved name survives restart and replay. A later activity time allows a new name.
- **Protected invariant:** A name change cannot block later deliveries or replace the chat's identity.

#### Entry A10: Message referencing unknown or deleted parent chat
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` with `message.upsert` whose `chat_id` is missing from `account_chats` or has `is_deleted == 1`.
- **Precondition:** The parent chat is missing or marked deleted, and no existing deletion record covers this delivery. Covered deliveries follow A14.
- **Expected disposition:** Exception `InvariantViolation("message references an unknown or deleted chat")`.
- **Expected state mutation:** Transaction rollback; checkpoint not advanced.
- **Expected non-mutation:** Orphan message is never inserted into `account_messages`.
- **Retryability:** `False` (unless parent chat is restored/re-created prior to message).
- **Persistent/restart expectation:** No orphan messages in persistent store.
- **Protected invariant:** Strict referential integrity (messages must belong to extant chats).

#### Entry A11: Message tombstone parent chat conflict
- **Classification:** `existing regression evidence`
- **Stimulus:** `ingest.delta` with `message.delete` where `chat_id` differs from canonical `account_messages.chat_id` for that `message_id`.
- **Precondition:** Message exists canonically under a different `chat_id`.
- **Expected disposition:** Exception `InvariantViolation("message tombstone conflicts with canonical conversation")`.
- **Expected state mutation:** Transaction rollback; checkpoint unchanged.
- **Expected non-mutation:** Message is not deleted; tombstone not created.
- **Retryability:** `False`.
- **Persistent/restart expectation:** No inconsistent tombstones.
- **Protected invariant:** Cross-conversation deletion isolation.

#### Entry A12: Message tombstone identity reused with different conversation
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` with `message.delete` where a tombstone for `message_id` already exists in `entity_tombstones`, but specifies a different `chat_id`.
- **Precondition:** Tombstone exists in `entity_tombstones`.
- **Expected disposition:** Exception `InvariantViolation("tombstone identity was reused with a different conversation")`.
- **Expected state mutation:** Transaction rollback.
- **Expected non-mutation:** Checkpoint unchanged.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Consistent tombstones preserved across restart.
- **Protected invariant:** Tombstone identity consistency.

#### Entry A13: Resurrection attempt of deleted chat via delta
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` with `chat.upsert` for a `chat_id` present in `entity_tombstones`.
- **Precondition:** `chat_id` recorded in `entity_tombstones`.
- **Expected disposition:** `accepted` (sequence consumed), but merge operation is a no-op (`_tombstoned()` returns True).
- **Expected state mutation:** `raw_ingest_events` appended; checkpoint advances; `account_chats.is_deleted` remains `1`.
- **Expected non-mutation:** Chat is NOT resurrected; `is_deleted` stays `1`; canonical revision does NOT increment.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Entity remains deleted after reopen.
- **Protected invariant:** Absolute deletion barrier (tombstones prevent resurrection).

#### Entry A14: Resurrection attempt of deleted message via delta
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.delta` with `message.upsert` for a message or chat with an upstream tombstone.
- **Precondition:** The message ID or its parent chat is recorded in `entity_tombstones`.
- **Expected disposition:** `accepted` (sequence consumed), without merging the message (`was_deleted()` returns true).
- **Expected state mutation:** `raw_ingest_events` appended; checkpoint advances.
- **Expected non-mutation:** The message remains absent. Neither the message store nor the delivery receipt contains its text. The canonical revision does not increment.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Entity remains deleted after reopen.
- **Protected invariant:** Message deletion barrier.

### 2.4 Bounded snapshot ingestion lifecycle

#### Entry CD01: Creator deletion and later delivery
- **Classification:** `normative behavior`
- **Stimulus:** A creator removes an account's messages, a conversation, a participant or an individual message.
- **Precondition:** The caller holds deletion authority for the account.
- **Expected disposition:** Removal is durable. Ordinary delivery of covered content is acknowledged without storing it. At participant deletion, map the participant's ID as a chat ID even if the chat is missing, unless a profile or inbound message establishes another owner. This mapping covers records that name only the chat. Earlier deletions keep their existing mappings. A later message can recreate a nameless chat.
- **Expected state mutation:** Record the latest of the request time, prior cutoff, ordinary send times and import start times in scope. For a single message retain the identifier permanently. Remove the affected rows and queue erasure. A later message can create a nameless chat. Only profile evidence records its owner.
- **Expected non-mutation:** Earlier content stays absent. A missing timestamp cannot establish later delivery, so the Agent sends a chat without a known activity time as a placeholder with a null `updated_at`. A returned chat cannot claim a history boundary that deletion or expiry removed.
- **Retryability:** Replayed and staged messages use the same cutoff. Commit requires every received message to be staged or accounted for as deliberately omitted. An unexpected ignored insert fails the transaction.
- **Persistent/restart expectation:** Migration 0041 reconciles earlier account cutoffs from retained managed requests before resetting receipts for streams with broad deletions. A first upload can resume if it depends on no old receipt and every received message is accounted for and admissible. Restore reconciles the greatest cutoff with current deletion authority.
- **Protected invariant:** A reader with an older snapshot cannot publish an erased inbox page. The last reader releases the log for cleanup.

#### Entry CD02: Snapshot coverage under current consent
- **Classification:** `normative behavior`
- **Stimulus:** A repair snapshot includes reading evidence.
- **Precondition:** The reading starts in the snapshot later than every stored reading, or the account stores it.
- **Expected disposition:** Accept evidence for current consent even during a pause or while settings take effect. Skip evidence of unknown readings, readings without matching consent and new readings that are not later than every stored one.
- **Expected state mutation:** Commit the other valid records with their checkpoint.
- **Expected non-mutation:** Skipped evidence confers no coverage. Live delivery still requires applied authorization.
- **Retryability:** An identical committed snapshot is a duplicate.
- **Persistent/restart expectation:** Only accepted evidence can establish coverage after restart.
- **Protected invariant:** A stale reading cannot prevent recovery of messages or certify coverage.

#### Entry CD03: Refused live coverage
- **Classification:** `normative behavior`
- **Stimulus:** A live coverage delta fails a coverage invariant.
- **Precondition:** The connection owns the active stream.
- **Expected disposition:** Send `ingest.rejected` followed by one `sync.required` with reason `invariant_failed`. Refuse already queued dependent deltas while waiting for that snapshot.
- **Expected state mutation:** A committed snapshot covering the refused sequence resumes delivery and permits another repair request for later events.
- **Expected non-mutation:** A refusal advances no checkpoint. Refused messages and snapshot frames do not request repair.
- **Retryability:** Repeated refusals without progress do not start more uploads.
- **Persistent/restart expectation:** The request belongs to one connection. Reconnection checks the durable checkpoint and staging again.
- **Protected invariant:** Missing evidence cannot cause an endless series of repair requests.

#### Entry CD04: Upload interrupted by deletion
- **Classification:** `normative behavior`
- **Stimulus:** A chunk or commit refers to an upload removed by a deletion.
- **Precondition:** The connection acknowledged that upload or offered to resume it.
- **Expected disposition:** Send `ingest.rejected` with `snapshot_incomplete` and close with 1013. A missing upload that was never offered or acknowledged receives only the rejection.
- **Expected state mutation:** The next handshake reads the checkpoint and any surviving upload together.
- **Expected non-mutation:** The rejected frame changes no checkpoint and requests no snapshot on the old connection.
- **Retryability:** Do not retry the rejected frame in isolation.
- **Persistent/restart expectation:** On ordinary resume the agent discards obsolete staging and reconciles the checkpoint before sending pending deltas. A matching server upload resumes at the requested chunk. A replacement must identify the exact pending upload.
- **Protected invariant:** A later delta cannot advance the checkpoint beyond a pending repair.

#### Entry CD05: Records of finished work
- **Classification:** `normative behavior`
- **Stimulus:** A new recovery interval, message check, capture report or inbox activation is saved.
- **Precondition:** The store holds earlier records of the same kind.
- **Expected disposition:** The new record is saved and the records that it replaces are removed in the same transaction.
- **Expected state mutation:** A recovery interval leaves the newest interval of the stream and the last one that the checkpoint has passed. A new check removes finished checks with their chats. The first report of a UTC day removes the counters of earlier days and the receipts of all earlier reports. An activation removes earlier activation records, and completed `projection_work` that both slots hold. Checks are removed up to 100 and the records of an activation up to 1,000 of each kind at a time.
- **Expected non-mutation:** Pending work, the active check and the visible generation stay. The full replay of a deletion stays until the deletion is complete. A complete deletion stays complete without it. The receipts of the current UTC day stay for every browser of the account, so a repeated report counts once.
- **Retryability:** Repeating the work leaves the same number of records.
- **Persistent/restart expectation:** An inbox file from before the removal has no matching activation. It is rebuilt from canonical data.
- **Protected invariant:** Repeated work does not enlarge a store.

#### Entry N01: Valid snapshot begin frame
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.snapshot` with `frame_kind == "begin"`, `through_seq >= checkpoint`, expected record counts, `chunk_count >= 0`.
- **Precondition:** No other upload is pending unless the begin names the upload to replace. For an Agent lease, the baseline equals the checkpoint unless Brain has recorded a restore gap or refused the next coverage event.
- **Expected disposition:** `accepted` with `next_expected_chunk_index = 0`.
- **Expected state mutation:** Row inserted into `snapshot_uploads` (`state='staging'`, `starting_checkpoint=checkpoint`, `begin_fingerprint`, record counts); stream created if not extant.
- **Expected non-mutation:** Checkpoint does not advance; canonical entity tables untouched.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Staging metadata persists across restart.
- **Protected invariant:** Bounded snapshot staging initialization.

#### Entry N02: Duplicate snapshot begin frame
- **Classification:** `normative behavior`
- **Stimulus:** Retransmission of `ingest.snapshot` begin with identical metadata and fingerprint.
- **Precondition:** Snapshot upload exists in `snapshot_uploads`.
- **Expected disposition:** `duplicate` with `next_expected_chunk_index` reflecting current upload progress.
- **Expected state mutation:** None.
- **Expected non-mutation:** Checkpoint and staging state unmutated.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Staging state maintained.
- **Protected invariant:** Idempotent snapshot initialization.

#### Entry N03: Conflicting snapshot begin frame
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.snapshot` begin reusing an existing `snapshot_id` with different record counts, `through_seq`, or `chunk_count`.
- **Precondition:** Snapshot upload exists with differing fingerprint.
- **Expected disposition:** `rejected` with code `chunk_conflict`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Upload record not overwritten; checkpoint unchanged.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Prior state preserved.
- **Protected invariant:** Snapshot identity immutability.

#### Entry N04: Concurrent snapshot staging rejection
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.snapshot` begin while another snapshot is already in `state == 'staging'`.
- **Precondition:** Uncommitted staging snapshot exists for this stream.
- **Expected disposition:** `rejected` with code `invariant_failed`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Existing staging upload untouched.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Existing staging upload unchanged across restart.
- **Protected invariant:** Single concurrent snapshot upload per stream.

#### Entry N05: Snapshot through_seq behind checkpoint at commit
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.snapshot` commit for a staged upload whose declared `through_seq < checkpoint`.
- **Precondition:** The begin was admitted and its complete declared chunks were staged without changing the stream checkpoint; the current checkpoint still exceeds `through_seq`.
- **Expected disposition:** Begin/chunks are admitted to staging; commit is `rejected` with code `invariant_failed`.
- **Expected state mutation:** Begin/chunks mutate staging only; the rejected commit causes no additional mutation.
- **Expected non-mutation:** The rejected commit does not advance the checkpoint or merge staged records into canonical state; the staged upload remains pending.
- **Retryability:** `False`.
- **Persistent/restart expectation:** The pending staging upload remains persistent; canonical state and checkpoint remain unchanged.
- **Protected invariant:** Snapshot high-water mark non-regression.

#### Entry N06: Valid ordered snapshot chunk frame
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.snapshot` chunk with `chunk_index == upload.next_chunk_index`, valid `entity_kind` ordering (chat -> message -> coverage_evidence), records count 1..100.
- **Precondition:** Upload in `staging` state; `chunk_index < upload.chunk_count`.
- **Expected disposition:** `accepted` with `next_expected_chunk_index = chunk_index + 1`.
- **Expected state mutation:** Row inserted in `snapshot_chunks`; only uncovered content, removal markers and coverage evidence enter the staging tables; `snapshot_uploads.next_chunk_index` incremented; received counts updated.
- **Expected non-mutation:** Checkpoint does NOT advance; canonical entity tables (`account_chats`, `account_messages`) NOT mutated.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Staged chunk rows persist across restart.
- **Protected invariant:** Staging isolation (data in staging is invisible to canonical reads).

#### Entry N07: Duplicate snapshot chunk replay
- **Classification:** `normative behavior`
- **Stimulus:** Retransmission of snapshot chunk with identical `chunk_index`, `entity_kind`, and records fingerprint.
- **Precondition:** Chunk already recorded in `snapshot_chunks`.
- **Expected disposition:** `duplicate` with `next_expected_chunk_index = upload.next_chunk_index`.
- **Expected state mutation:** None.
- **Expected non-mutation:** No duplicate records inserted.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Idempotent replay.
- **Protected invariant:** Chunk-level idempotency.

#### Entry N08: Conflicting snapshot chunk frame
- **Classification:** `existing regression evidence`
- **Stimulus:** Snapshot chunk presenting a `chunk_index` already staged, but with different records or differing `entity_kind`.
- **Precondition:** Chunk exists with different fingerprint.
- **Expected disposition:** `rejected` with code `chunk_conflict`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Staged chunk records not overwritten.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Staged material uncorrupted.
- **Protected invariant:** Chunk immutability.

#### Entry N09: Snapshot chunk sequence gap
- **Classification:** `normative behavior`
- **Stimulus:** Snapshot chunk where `chunk_index != upload.next_chunk_index`.
- **Precondition:** Chunk arrives out of order (e.g. chunk 2 when chunk 1 expected).
- **Expected disposition:** `gap` with code `sequence_gap`, `retryable = True`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Staging tables unmutated; `next_chunk_index` unchanged.
- **Retryability:** `True` (Agent should send expected chunk).
- **Persistent/restart expectation:** Gap rejected cleanly.
- **Protected invariant:** Strictly contiguous chunk ingestion.

#### Entry N10: Snapshot entity kind ordering violation
- **Classification:** `existing regression evidence`
- **Stimulus:** Snapshot chunk with `entity_kind` violating monotonic order (e.g. `chat` chunk arriving after `message` chunk was already staged).
- **Precondition:** `kind_order[payload.entity_kind] < kind_order[upload.last_entity_kind]`.
- **Expected disposition:** `rejected` with code `invariant_failed`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Out-of-order chunk rejected.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Staging tables remain uncorrupted across restart.
- **Protected invariant:** Deterministic snapshot staging topological order.

#### Entry N11: Snapshot chunk without begin frame
- **Classification:** `normative behavior`
- **Stimulus:** `ingest.snapshot` chunk for a `snapshot_id` not present in `snapshot_uploads`.
- **Precondition:** Upload does not exist.
- **Expected disposition:** `rejected` with code `snapshot_incomplete`.
- **Expected state mutation:** None.
- **Expected non-mutation:** No chunk inserted.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Persistent storage remains unchanged.
- **Protected invariant:** Snapshot lifecycle sequencing (begin must precede chunks).

#### Entry N12: Oversized snapshot chunk frame
- **Classification:** `normative behavior`
- **Stimulus:** Snapshot chunk frame whose encoded JSON size exceeds 512 KiB (`MAX_SNAPSHOT_FRAME_BYTES`).
- **Precondition:** Raw payload size > 524,288 bytes.
- **Expected disposition:** Exception `InvariantViolation("snapshot frame exceeds 512 KiB")`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Frame rejected before staging.
- **Retryability:** `False`.
- **Persistent/restart expectation:** No malformed or oversized frame written to disk.
- **Protected invariant:** Bounded memory and frame size limits.

#### Entry N13: Oversized individual snapshot record
- **Classification:** `normative behavior`
- **Stimulus:** Snapshot chunk containing an individual record exceeding 384 KiB (`MAX_SNAPSHOT_RECORD_BYTES`).
- **Precondition:** Single record size > 393,216 bytes.
- **Expected disposition:** Validation rejection during protocol model validation.
- **Expected state mutation:** None.
- **Expected non-mutation:** Frame dropped before repository admission.
- **Retryability:** `False`.
- **Persistent/restart expectation:** No oversized record admitted to disk.
- **Protected invariant:** Bounded record size limits.

#### Entry N14: Valid snapshot commit
- **Classification:** `existing regression evidence`
- **Stimulus:** `ingest.snapshot` commit with `chunk_count == upload.chunk_count`.
- **Precondition:** Upload in `staging` state; all expected chunks and record counts match staged totals; `starting_checkpoint == current_checkpoint`.
- **Expected disposition:** `accepted` with `snapshot_committed = True`.
- **Expected state mutation:** In single transaction: staged chats merged to `account_chats`; staged messages merged to `account_messages`; coverage applied; `committed_snapshots` recorded; `ingest_checkpoints.checkpoint` advanced to `through_seq`; `snapshot_uploads.state` set to `'committed'`; staging records purged from `snapshot_chat_records`, `snapshot_message_records`, `snapshot_coverage_records`; canonical revision incremented; `projection_work` queued.
- **Expected non-mutation:** Tombstones remain in force. Agent baseline snapshots contain no message bodies. When the repository merges a snapshot with bodies, a different chat, sender, sent time or direction for a saved message rolls back the snapshot. Different wording alone leaves the saved message unchanged and records the mark from A07.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Full committed state survives restart; staging tables empty.
- **Protected invariant:** Atomic snapshot commit; checkpoint advancement; staging cleanup.

#### Entry N15: Duplicate snapshot commit replay
- **Classification:** `existing regression evidence`
- **Stimulus:** Retransmission of snapshot commit for an already committed snapshot.
- **Precondition:** `upload.state == 'committed'`.
- **Expected disposition:** `duplicate` with `snapshot_committed = True`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Checkpoint and canonical tables unchanged.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Idempotent replay.
- **Protected invariant:** Snapshot commit idempotency.

#### Entry N16: Incomplete snapshot commit attempt
- **Classification:** `normative behavior`
- **Stimulus:** Snapshot commit arriving when staged chunks or record counts do not match begin declarations.
- **Precondition:** `next_chunk_index != chunk_count` or received record counts != expected record counts. A message with different wording counts as received before the merge.
- **Expected disposition:** `rejected` with code `snapshot_incomplete`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Checkpoint does NOT advance; staging records remain staged.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Incomplete staging uncommitted; preserved across restart.
- **Protected invariant:** Atomicity and completeness of snapshot state.

#### Entry N17: Snapshot commit chunk count conflict
- **Classification:** `normative behavior`
- **Stimulus:** Snapshot commit specifying `chunk_count` differing from `upload.chunk_count` declared at begin.
- **Precondition:** Snapshot upload exists in staging.
- **Expected disposition:** `rejected` with code `chunk_conflict`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Staging unchanged.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Staging state unchanged across restart.
- **Protected invariant:** Snapshot manifest agreement.

#### Entry N18: Checkpoint race during snapshot staging
- **Classification:** `existing regression evidence`
- **Stimulus:** Snapshot commit executed when `current_checkpoint != upload.starting_checkpoint`.
- **Precondition:** Concurrent delta advanced the stream checkpoint while snapshot was being uploaded.
- **Expected disposition:** `rejected` with code `invariant_failed`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Snapshot NOT committed; checkpoint stays at new value.
- **Retryability:** `False` (requires fresh snapshot begin from new checkpoint).
- **Persistent/restart expectation:** Checkpoint race causes clean rejection without mutating disk.
- **Protected invariant:** Snapshot consistency isolation against stream checkpoint drift.

#### Entry N19: Snapshot staging isolation
- **Classification:** `normative behavior`
- **Stimulus:** Query canonical read model while snapshot upload is in `staging` state.
- **Precondition:** Chunks 0..K staged in `snapshot_chat_records` / `snapshot_message_records`.
- **Expected disposition:** Staged records are completely invisible to `HistoryAnalyticsSource.account_read_model()` and `HistoryRepository.conversation_exists()`.
- **Expected state mutation:** None.
- **Expected non-mutation:** Canonical tables reflect only prior committed revision.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Staging isolation maintained across reopen until committed.
- **Protected invariant:** Staging read isolation.

#### Entry N20: Snapshot resurrection prevention
- **Classification:** `normative behavior`
- **Stimulus:** Snapshot chunk contains chat or message records for entities present in `entity_tombstones`.
- **Precondition:** Entities tombstoned in `entity_tombstones`.
- **Expected disposition:** Snapshot commit succeeds, but staged records matching `entity_tombstones` are filtered out during merge via `LEFT JOIN entity_tombstones ... WHERE t.entity_id IS NULL`.
- **Expected state mutation:** Active canonical entities merged; chat tombstones persist and deleted messages remain absent.
- **Expected non-mutation:** Deleted entities NOT revived.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Tombstone barrier persists across restart.
- **Protected invariant:** Deletion barrier holds across bulk snapshot admission.

### 2.5 Agent durable delivery transitions

These Agent rules narrow the general repository snapshot operations above.
A restored checkpoint below the last durable confirmation is a missing interval.
Brain records the interval and withdraws reading and catch-up proof before
requesting repair. Agent keeps the confirmed number, invalidates stale jobs
and comparisons, and preserves pending events and request limits. The repair
baseline cannot recreate text. A known missing message prevents a new history
boundary for that conversation until it is observed again or removed.
A coverage refusal can skip only the refused event. In either repair, Brain
ignores queued proof through the frozen cutoff, including old check IDs on
otherwise valid deliveries. Delivery can resume without claiming completeness.

An expired message or an encoded message frame over 524,288 bytes becomes
a `delivery.gap` at its original sequence. It carries a reason and the last
queued sequence at the time of the gap. It carries neither text nor a check ID.
Brain accepts it only at the next sequence or as an already committed retry.
Brain invalidates reading proof and ignores obsolete proof up to the supplied
cutoff in the same transaction as the checkpoint. A later delivery can succeed
without filling that gap. The seven-day browser deadline starts at first save.
The browser removes expired text on return even if the desktop is unavailable.

#### Entry AG01: Agent enqueue semantic change
- **Classification:** `normative behavior`
- **Stimulus:** Agent calls `outbox.enqueue(change)`.
- **Precondition:** Change contains novel or updated material.
- **Expected disposition:** Returns enqueued outbox item.
- **Expected state mutation:** `meta.last_source_seq` incremented by 1; outbox record stored with `source_seq = last_source_seq`; entity store updated; `meta.outbox_count` incremented.
- **Expected non-mutation:** `acknowledged_source_seq` unchanged.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Outbox item persists in IndexedDB.
- **Protected invariant:** Monotonic Agent source sequence allocation.

#### Entry AG02: Agent enqueue semantic no-op
- **Classification:** `normative behavior`
- **Stimulus:** Agent calls `outbox.enqueue(change)` with entity material identical to stored entity (`normalizedMaterialEqual` returns True).
- **Precondition:** Entity exists with matching material. A message receipt compares keyed tags for immutable fields, exact text and kind, plus bounded observation facts. A receipt that depends on evidence lost in a restore needs a fresh observation.
- **Expected disposition:** Returns `null`.
- **Expected state mutation:** None.
- **Expected non-mutation:** `meta.last_source_seq` NOT incremented; NO record written to outbox; `meta.outbox_count` unchanged.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Outbox remains unaffected.
- **Protected invariant:** Semantic no-ops do not consume sequence numbers.

#### Entry AG03: Atomic message enqueue with placeholder parent
- **Classification:** `normative behavior`
- **Stimulus:** Agent calls `outbox.enqueueMessageWithParent(messageChange, parentChange)`.
- **Precondition:** Matching `chat_id`.
- **Expected disposition:** Atomic commit of parent chat (if not extant) and message.
- **Expected state mutation:** If parent chat is new, allocates sequence `N`, message allocates `N+1`; the queue stores both events and the message index stores only a receipt in the same transaction.
- **Expected non-mutation:** No partial insertion if validation fails.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Outbox transaction commits atomically in IndexedDB.
- **Protected invariant:** Dependency-closed acquisition before outbound transmission.

#### Entry AG04: Ingestion acknowledgement prefix trimming
- **Classification:** `normative behavior`
- **Stimulus:** Agent receives a committed delta acknowledgement or an authenticated session checkpoint. Upload progress alone does not count.
- **Precondition:** `committed_source_seq <= meta.last_source_seq`.
- **Expected disposition:** `acknowledged`.
- **Expected state mutation:** `meta.acknowledged_source_seq = max(meta.acknowledged_source_seq, committed_source_seq)`; confirmed chats advance and the committed outbox prefix is removed in the same transaction. No confirmed message body remains in the browser stores.
- **Expected non-mutation:** Unacknowledged items (`source_seq > committed_source_seq`) preserved.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Trimming is durable across restart.
- **Protected invariant:** Bounded outbox queue size; at-least-once delivery guarantee.

#### Entry AG05: Agent snapshot preparation
- **Classification:** `normative behavior`
- **Stimulus:** Agent triggers `outbox.createSnapshot(snapshotId)`.
- **Precondition:** No pending snapshot in building state.
- **Expected disposition:** Manifest initialized.
- **Expected state mutation:** The manifest freezes the confirmed sequence, zero for a fresh stream. Only a recorded refusal allows crossing the next queued coverage event. A repair freezes the last queued sequence as the cutoff for obsolete reading evidence.
- **Expected non-mutation:** Entity stores and outbox unmutated.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Building snapshot manifest persists in IndexedDB.
- **Protected invariant:** Point-in-time snapshot boundary.

#### Entry AG06: Agent progressive snapshot chunk building
- **Classification:** `normative behavior`
- **Stimulus:** Agent calls `outbox.buildNextSnapshotChunk()`.
- **Precondition:** Manifest in `building` state.
- **Expected disposition:** Emits chunk (1..100 records) bounded to <= 458,752 target bytes.
- **Expected state mutation:** Store each chunk and advance the scan cursor atomically. Send confirmed chats first, then confirmed message deletions. During restore, mark outstanding gaps by conversation.
- **Expected non-mutation:** New observations remain queued. Neither live message bodies nor coverage evidence enter Agent snapshot chunks.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Staged chunks persist in IndexedDB.
- **Protected invariant:** Chunk sizing limits; non-blocking live operation during snapshot generation.

#### Entry AG07: Agent snapshot commit acknowledgement
- **Classification:** `normative behavior`
- **Stimulus:** Agent receives `ingest.ack` with `snapshotProgress.committed == True`.
- **Precondition:** Manifest in `ready` state; `committedSourceSeq == manifest.through_seq`.
- **Expected disposition:** Snapshot acknowledged.
- **Expected state mutation:** Delete staged chunks and the manifest. Clear the pending snapshot and replay the pending suffix in sequence order.
- **Expected non-mutation:** Entity stores retain their latest state.
- **Retryability:** `False`.
- **Persistent/restart expectation:** Outbox trimming and staging cleanup persist in IndexedDB.
- **Protected invariant:** Snapshot delivery completion and staging reclamation.

#### Entry AG08: Agent reconnect and outbox replay prefix
- **Classification:** `existing regression evidence`
- **Stimulus:** Agent WebSocket reconnects and receives `agent.session` with `committed_source_seq = K`.
- **Precondition:** Outbox contains records from `K + 1` to `last_source_seq`.
- **Expected disposition:** Agent retransmits unacknowledged records in strictly contiguous ascending sequence order.
- **Expected state mutation:** Session state updated.
- **Expected non-mutation:** No gaps in replay stream; no records omitted.
- **Retryability:** `True`.
- **Persistent/restart expectation:** Unacknowledged replay prefix survives restart in IndexedDB.
- **Protected invariant:** Lossless durable replay across connection drops.

#### Entry AG09: Agent reading replaced by a later one
- **Classification:** `normative behavior`
- **Stimulus:** The history coordinator runs while the store holds readings other than the current one.
- **Precondition:** The account partition and its authorization are current.
- **Expected disposition:** The replaced readings are removed before the next page is read.
- **Expected state mutation:** Remove their evidence, then the chat jobs of each list, then the list, in transactions of at most 100 rows. `entity_counts.coverage_evidence` changes with the rows. The extension version that found a contradiction is kept for the conversation, once, until another version has read the conversation or the conversation is deleted.
- **Expected non-mutation:** The current reading, the outbox and its sequence numbers stay. A list that closed before its end stays as the record of when to try again. Evidence of a message check is delivered without an entry in the evidence store.
- **Retryability:** An interrupted removal continues on the next run.
- **Persistent/restart expectation:** The list is removed last, so a restart finds what is left. The same extension version does not read a refused conversation again, also after a new consent or a repair. Every reading reports the refusal as `chat_unreadable` after its list has ended. When nothing else is missing, the account status is then `current` with reason `chats_unreadable` and a count, not `behind`. Another version reads the conversation again.
- **Protected invariant:** Repeated readings do not enlarge the browser store.

---

## 3. Quality scenarios

The six mandatory quality scenarios from Section 11 are defined with explicit stimulus, environment, required response, and response measures:

| Scenario | Quality attribute | Stimulus / Environment | Required response | Response measure |
|---|---|---|---|---|
| **QS-1** | Canonical integrity | `source_seq = N + 2` arrives at Brain while committed checkpoint is `N`. | Reject frame with `code="sequence_gap"`, `retryable=True`; do not mutate state. | Checkpoint stays `N`; canonical digest and revision unchanged; error details specify expected sequence `N + 1`. |
| **QS-2** | Ingestion idempotency | Committed event is retransmitted by Agent after dropped network ACK. | Identify duplicate by `(event_id, fingerprint)`; return status `duplicate`. | Canonical semantic state, checkpoint, and revision unchanged; no duplicate entity or event row created. |
| **QS-3** | Snapshot integrity | Staged chunk index `I` is retransmitted with conflicting material or invalid kind order. | Reject conflicting chunk with `code="chunk_conflict"` or `code="invariant_failed"`. | Staging tables uncorrupted; no partial canonical mutation; next expected chunk index unchanged. |
| **QS-4** | Deletion closure | Deleted entity returns via stale delta, snapshot chunk, reconnect replay, or repair stream. | Deletion barrier (`entity_tombstones`) suppresses resurrection. | Deleted entity absent from canonical read model (`HistoryAnalyticsSource`), `is_deleted` remains 1; revision not incremented. |
| **QS-5** | Storage durability | Backend process terminates abruptly after accepted transaction; repository reconstructed on reopen. | Reopen same encrypted SQLite file; recover exact committed state. | Checkpoint, event log, canonical entities, tombstones, and revision equal pure reference model. |
| **QS-6** | Agent delivery durability | Agent disconnects, restarts background worker, or drops connection mid-flight. | Durable outbox (`IndexedDB`) preserves exact replay prefix from `acknowledged_source_seq + 1`. | Zero lost events; zero out-of-order deliveries; no re-allocation of sequence numbers for existing items. |

---

## 4. Independent reference models

Reference models do not import production persistence or merge code.

### 4.1 Brain independent reference model (`tests/state_models/brain_ingestion_model.py`)

- **Scope:** Pure in-memory representation tracking:
  - `checkpoint`: integer high-water sequence mark per stream.
  - `canonical_revision`: integer account revision.
  - `chats`: dictionary mapping `chat_id` to canonical chat value.
  - `messages`: dictionary mapping `message_id` to canonical message value.
  - `tombstones`: set of `(kind, entity_id)` pairs.
  - `committed_events`: dictionary mapping `event_id` to `(source_seq, fingerprint)`.
  - `pending_snapshot`: structure tracking staged snapshot identity, chunk indices, and staged entity sets.
- **Independence rules:**
  - MUST NOT import `HistoryRepository` or `IngestionService`.
  - MUST NOT execute SQL statements or import production SQL definitions.
  - MUST NOT call `_merge_chat`, `_merge_message`, or `_delete_entity`.
  - MUST NOT use production fingerprinting routines directly if doing so masks transition errors.
  - MAY import protocol value types (`RawChat`, `RawMessage`, `StreamKey`) for data carrier purposes only.

### 4.2 Agent independent reference model (`tests/state_models/agent_delivery_model.py`)

- **Scope:** Pure reference model tracking:
  - `account_epoch`: integer epoch.
  - `last_source_seq`: highest allocated source sequence.
  - `acknowledged_source_seq`: highest confirmed sequence from Brain.
  - `outbox_items`: ordered list of unacknowledged delivery items.
  - `stored_entities`: dictionary of local entity state.
  - `pending_snapshot`: active snapshot building state.
- **Harness architecture:**
  - The Node harness (`extension/qualification/ingestion-model-harness.mjs`) drives the Store worker’s TypeScript outbox, merge rules, IndexedDB adapter and WebSocket client. The local worker extends these implementations with command support.
  - Python tests issue JSON-line commands over stdin and receive structured state snapshots over stdout.
  - Node process remains alive for the duration of a generated test case to avoid per-step process creation overhead.
  - A Python model alone cannot qualify production Agent behavior. Run it against the production outbox through the harness.

---

## 5. Per-transition oracle and permanent falsifiers

### 5.1 Oracle comparison points

After **every** generated state machine transition, the test harness evaluates:
1. `disposition`: `accepted`, `duplicate`, `gap`, or `rejected`.
2. `checkpoint`: current stream sequence number.
3. `rejection_code`: error code matching protocol schema (`sequence_gap`, `chunk_conflict`, `invariant_failed`, etc.).
4. `retryable`: boolean retry indicator.
5. `canonical_revision`: incremented if and only if semantic state changed.
6. `logical_entities`: complete match of active chats, messages, and tombstones between production store and reference model.
7. `staging_isolation`: assert staging tables contain zero uncommitted items visible to canonical readers.
8. `non_mutation`: on `rejected`, `duplicate`, or `gap`, verify before-state equals after-state.

### 5.2 Metamorphic history equivalence

The oracle asserts metamorphic equivalence across valid execution variants:
$$\text{CleanHistory} \equiv \text{History} + \text{DuplicateFrames} \equiv \text{History} + \text{LostAckRetry} \equiv \text{History} + \text{ReopenCutPoints}$$

### 5.3 Permanent oracle falsifiers

Permanent faulty adapters verify that the oracle detects each violation:

1. **`BrokenGapAdapter`:** Advances the stream checkpoint upon receiving a sequence gap.
   - *Target failure:* Catches improper sequence advancement on non-contiguous frames.
2. **`BrokenDuplicateAdapter`:** Mutates state or increments canonical revision when processing an exact duplicate event.
   - *Target failure:* Catches idempotency regressions.
3. **`BrokenDeletionAdapter`:** Allows a tombstoned entity to be updated or resurrected by a subsequent delta or snapshot.
   - *Target failure:* Catches deletion closure and resurrection regressions.
4. **`BrokenReopenAdapter`:** Discards or drops committed checkpoint / entity state across repository close and reopen.
   - *Target failure:* Catches persistence and durability loss across process boundaries.

---

## 6. Persistent runtime and SQLite qualification design

### 6.1 Required production SQLite profile

Authoritative local Brain persistence requires the following audited SQLite / SQLCipher profile:

```text
PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;           -- (value 2)
PRAGMA foreign_keys = ON;            -- (value 1)
PRAGMA busy_timeout = 5000;          -- (or 7500 ms)
PRAGMA cipher_memory_security = OFF; -- (Windows packaging compatibility)
PRAGMA cipher_plaintext_header_size = 0;
```

- **Encryption:** SQLCipher 256-bit AES encryption with 32-byte device-bound key managed by `LocalDataKey` / DPAPI.
- **Concurrency:** Each read or transaction has a `check_same_thread=False` connection to itself, and writers use SQLite `BEGIN IMMEDIATE` serialization. `_connection_locks` protect connection accounting and lifecycle changes, not transaction execution.
- **Order of changes:** What the event loop starts in the message store, which is every save, removal and change of a lease or of the history settings, runs through `CanonicalSQLite.writer`, one at a time in the order it arrives, each in a thread while the event loop goes on. Work that has a thread of its own, such as a synchronous endpoint, the retention sweep, the projection and the acknowledgement of a clean-up, takes no turn, and SQLite orders it among the others. A change keeps its turn until it has ended, also when its caller is cancelled. A lease changes only within such a turn, so the lease check and the write it admits stay one unit. The clean-up after a removal takes a turn only for each of its marks. Closing the program refuses everyone who still waits, and returns when the running change has ended. `tests/loop_writes.py` lists the functions that still change a store on the event loop, and a test in which any other function does it fails.
- **Limit during a removal of saved data:** It holds the sign-in store until it has committed, so a sign-in at that moment can hold up the event loop for up to `busy_timeout`.
- **Limit during a removal of about ten seconds or more:** The extension's connection can reach its ten-second call limit or fill its queue of eight frames and end, and the extension then reconnects and sends again what was not acknowledged.
- **Connection model:** `_TrackedConnection` counts open connections. While the app runs, `LocalSQLite.lend` can reuse up to eight idle connections per file across the process. A connection returns only to the same store owner. Each operation has its own connection and must release its cursors before returning it. Reuse requires a successful operation, no active transaction, restored settings and handlers, and a cleared page cache.
- **Opening a store:** Ordinary reads, snapshots, writes and backups use SQLite `mode=rw` so they cannot recreate a missing file. Only initialization and migration request creation through `fresh(create=True)`. An ordinary open can still convert a restored file to WAL. Readers that require the file to be in WAL mode already pass `require_wal=True` and refuse a different journal mode.
- **File checks:** Before a new borrow or reuse, the store checks private permissions, a single link and the absence of path aliases. For reuse, the database and both sidecars must also match the identities recorded at opening. A failed check ends the operation and retires the idle connections on a mismatch. A fresh sign-in store outside reuse can still secure a restored copy during admission. On Windows, even a read-only inspection of a live store can create sidecars, so it uses the same private creation step.
- **Lifetime:** Ordinary operations reopen a connection once its age reaches `KEPT_SECONDS` (60 seconds). This bounds reuse of the cached schema. The limit applies when borrowing, not during an operation or to dedicated connections such as the question pool. Exclusive work first closes idle connections. Copies, restores and migrations open their own connections.
- **Write-ahead log:** When the last operation ends, the sign-in store, inbox and analysis store try to empty the WAL if no dedicated connection holds the file open. The scheduler keeps such a connection to the analysis store and checkpoints it separately. The message store records each removal, including deletion of all messages, until a successful truncating checkpoint covers it. An operation ending with an idle connection available retries pending work, including when a backup, processing batch or question ends last.

### 6.2 Distinction between local development and shipped package

- Local Python execution in development uses Python 3.13.6, `sqlcipher3==0.6.2`, linked to SQLite 3.51.1 with SQLCipher 4.12.0 community (dated local probe: 2026-09-09).
- The production shipped product is packaged via PyInstaller on Windows using Python 3.11 as specified in `.github/workflows/ci.yml` and `packaging/build-windows.ps1`.
- Local Python test runs qualify algorithmic state-machine transitions; they do not constitute release qualification of the packaged Windows Store binary. Packaged Windows and hosted-runner native versions must be measured dynamically in their actual environments.

### 6.3 SQLite durability advisory evaluation and qualification status

- **Dated Local Observation (2026-09-09):** Local environment probe records Python 3.13.6, `sqlcipher3==0.6.2`, SQLite 3.51.1, and SQLCipher 4.12.0 community.
- **Upstream Advisory Evaluation:**
  - The official SQLite WAL-reset advisory identifies a database corruption risk affecting SQLite versions 3.7.0 through 3.51.2, fixed in SQLite 3.51.3 (with backports 3.44.6 and 3.50.7). Sources: [SQLite WAL Reset Bug](https://sqlite.org/wal.html#walresetbug) and [SQLite Release 3.51.3](https://sqlite.org/releaselog/3_51_3.html).
  - The failure trigger requires WAL mode combined with two or more connections to the same database across separate threads or processes exhibiting concurrent write and checkpoint behavior.
  - SQLCipher 4.14.0 incorporates SQLite 3.51.3 and strongly recommends that all WAL-mode applications upgrade: [SQLCipher 4.14.0 Release](https://github.com/sqlcipher/sqlcipher/releases/tag/v4.14.0).
  - In the current codebase, `app/persistence/database.py` enforces WAL mode (`PRAGMA journal_mode = WAL`) and synchronous FULL (`PRAGMA synchronous = FULL`), with `check_same_thread=False` connections that serve one read or transaction at a time. In-process `_connection_locks` guard connection transition accounting and exclusive lifecycle phases, but individual transaction `BEGIN IMMEDIATE` and commit operations execute outside those locks. While SQLite `BEGIN IMMEDIATE` provides writer serialization, multiple concurrent application connections/threads and active SQLite checkpoint behavior remain relevant and unexcluded.
  - Consequently, the local development profile cannot be qualified as unaffected by the upstream advisory. (No claim is made that corruption has occurred).
- **Fixed runtime and hosted qualification:**
  - `packaging/sqlcipher/` builds a checksum-pinned Windows wheel with SQLCipher 4.17.0 and SQLite 3.53.3. Runtime probes verify encrypted readback, wrong-key rejection, integrity checks, and the native versions loaded by Python and the frozen executable.
  - Hosted Windows CI and release-package runs must build and probe that wheel and retain its provenance before the shipped runtime is considered production-equivalent.
  - Version numbers and advisory ranges are dated observations. Re-evaluate current upstream advisories against every deployed runtime.

---

## 7. CI baseline and shrinking benchmark design

### 7.1 Named calibration profiles

Named profiles keep stateful Hypothesis generation within a controlled CI budget. The table records the current required profiles; broader stress profiles may be run separately for local calibration.

| Profile | Suite | Target examples × steps | Backend | Focus |
|---|---|---:|---|---|
| **Tier A General** | Brain Ingestion | 15 × 20 | In-memory | Broad state-space exploration |
| **Tier A Deletion** | Brain Ingestion | 10 × 20 | In-memory | Tombstone and resurrection stress |
| **Agent Tier A General** | Agent Outbox | 5 × 10 (locally calibrated) | Persistent Node harness | Durable outbox and framing semantics |
| **Agent Tier A Deletion** | Agent Outbox | 4 × 10 (locally calibrated) | Persistent Node harness | Deletion, reconnect, and snapshot stress |
| **Tier B General** | Brain SQLite | 15 × 25 | File-backed SQLCipher | Transaction, reopen, and durability |
| **Tier B Deletion** | Brain SQLite | 10 × 20 | File-backed SQLCipher | Durable deletion closure across reopen |
| **Windows Smoke** | Persistence Factory | ~5 × 12 + regressions | Production LocalSQLite | Windows-specific filesystem semantics |

If CI budget pressure requires tuning, example counts must be reduced before removing critical transition families or invariant assertions.

### 7.2 Deletion profile guarantee

At least **40% of generated CI histories** use deletion profiles. They create entities before replay, stale delivery, snapshot re-ingestion, and restart operations.

### 7.3 Shrinking benchmark protocol

When a stateful invariant fails, Hypothesis shrinks the operation trace to a minimal sequence. The benchmark must record:
- Wall-clock duration of shrinking phase.
- Number of transitions in minimized reproducer.
- Reproduction trace converted into permanent deterministic regression in `tests/test_history_v2.py`.

### 7.4 Response measure and budget thresholds

- **Target:** Generated ingestion and analytics assurance must add $\le 5\%$ to the p95 pull-request critical-path duration on standard runners.
- **Hard review threshold:** $> 10\%$ added p95 pull-request duration requires explicit engineering trade-off review and profile downsizing.
- **Dynamic Measurement:** Execution duration, example counts, transitions executed, SQLite reopens, failure shrink durations, runner OS, and Python/SQLite/Hypothesis versions must be captured dynamically from the runner environment.

---

## 8. Implementation status and qualification limits

### 8.1 Discrepancy between in-memory `IngestionService` and authoritative `HistoryRepository`

1. **Snapshot requirements:** In-memory `IngestionService` (`app/transport/ingestion.py`, line 283) enforces that a complete monolithic snapshot must precede any delta. In contrast, authoritative `HistoryRepository` (`app/persistence/history.py`) supports progressive chunked staging (`begin_snapshot`, `add_snapshot_chunk`, `commit_snapshot`).
2. **Coverage evidence:** `HistoryRepository` natively ingests and persists historical coverage evidence (`coverage.observed`, `CoverageEvidence` types). `IngestionService` does not support coverage evidence.
3. **Tombstone tables:** `HistoryRepository` records permanent tombstones in `entity_tombstones` with stream epoch and source sequence. `IngestionService` pops deleted entities from in-memory dictionaries without persistent tombstone barriers.

*Disposition:* `HistoryRepository` is the sole canonical persistence authority. `IngestionService` is a legacy in-memory helper and must not be used as the reference oracle for canonical persistence.

### 8.2 Executable verification

- `tests/state_models/brain_ingestion_model.py` and `tests/stateful/test_brain_ingestion.py` verify the in-memory reference model and canonical-ingestion state machine.
- `tests/state_models/sqlite_brain_adapter.py` and `tests/stateful/test_brain_persistent_ingestion.py` repeat the contract through fresh repository objects over one encrypted canonical file.
- `extension/qualification/ingestion-model-harness.mjs` drives the production durable outbox and encrypted IndexedDB adapter through reconnect, restart, snapshot, and deletion histories.
- `tests/hardening/falsifiers/test_falsifiers.py` proves that the shared oracle rejects gap, duplicate, deletion, staging, reopen, and split-commit faults.

Packaged-runtime evidence requires hosted Windows runners to probe the pinned SQLCipher wheel and frozen executable. The rebuild equivalence contract covers derived-state deletion.
