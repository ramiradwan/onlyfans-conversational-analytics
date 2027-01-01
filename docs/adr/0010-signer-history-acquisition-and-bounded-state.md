# ADR 0010: Integrate signer history acquisition with bounded account-scoped state

- Status: accepted
- Amended: 2027-01-01 (replace values that Brain cannot hold and keep the first saved version of a message).
- Amended: 2027-01-01 (remove the records of finished and replaced work).
- Amended: 2026-12-31 (keep an unknown chat activity time unknown).
- Amended: 2026-12-30 (keep each account’s working period on upgrade).
- Amended: 2026-12-29 (erase messages on deletion and retain delivery receipts without message text).
- Amended: 2026-12-27 (keep the saved chat name on activity time ties).
- Amended: 2026-12-27 (remove browser text on durable confirmation and preserve restore gaps).
- Amended: 2026-12-27 (keep the first saved wording when a message differs).
- Amended: 2026-12-27 (repair individual conversations in the active reading).
- Amended: 2026-12-27 (ordinary delivery after a creator deletion).
- Amended: 2026-12-24 (readers leave out expired messages before their removal).
- Amended: 2026-12-22 (stream membership tables removed).
- Amended: 2026-12-20 (message observations, explicit reply links and provider pause).
- Amended: 2026-12-19 (align inbox storage with ADR 0020).
- Amended: 2026-12-19 (repeated upstream deletions and restore authority).
- Amended: 2026-12-19 (scoped snapshot replay and recovery after restore).
- Amended: 2026-12-19 (message replay and initial slot materialization).
- Amended: 2026-12-18 (message expiry and raw event references).
- Amended: 2026-12-17 (canonical change record and reader position).
- Supersedes: the protocol-v1 and monolithic-snapshot compatibility statements in ADRs 0004, 0005, 0006, and 0009

## Context

Passive capture cannot recover conversation history that was not observed while the MV3 Agent was active. `local-authenticated-read-connector` can perform authenticated, read-only platform requests, but it must not become a scheduler, persistence layer, or second ingestion protocol. Full histories can also exceed worker memory, WebSocket frame, frontend store, and browser DOM limits.

The product therefore needs one account-safe acquisition path, scalable repair, deterministic canonical identity, truthful coverage semantics, and bounded Bridge state.

## Decision

Ship one zero-user coordinated schema replacement using protocol version `"2"`. Protocol, Agent configuration schema, extension release, signer package/signing-generation schema, IndexedDB schema, and SQLite schemas remain independently versioned. No v1 fallback, dual-write path, or legacy importer is added.

### Ownership

- The signer package validates and executes exactly one typed read page. It returns normalized items, an opaque continuation, and explicit boundary evidence.
- Agent owns consent/session/identity gates, cross-page scheduling, retry, cursor advancement, durable jobs, normalization, merging, deduplication, recovery, and raw-delta sequencing.
- Brain owns authorization, canonical persistence, deterministic conflict enforcement, coverage derivation, projections, message-page authorization, and Bridge state.
- Bridge consumes only Brain-owned summaries, revisions, paged history, settings, and status dimensions.

Raw response bodies are discarded immediately. Persistent Agent state contains normalized entities, tombstones, opaque upstream cursors, and safe boundary evidence only. Signing generations, cookies, signing headers, upstream cursors, and raw bodies never cross the Agent boundary.

### Agent account isolation and identity

Only `agent_installation_id` is installation-global. **Narrowed by [ADR 0021](0021-encrypted-extension-persistence.md): Full mode also retains one opaque, DPAPI-protected active-account bootstrap that exposes neither the account nor its credential at rest.** Each Brain-authorized creator account has a separately named IndexedDB database derived from a stable account hash, with the exact account identifier verified in its encrypted metadata. Stream/checkpoint state, applied configuration, command results, entities, tombstones, jobs, coverage, signer generations, outbox entries, and snapshot state are account-partitioned. Account epoch and job lease checks fence every asynchronous commit.

Canonical Brain identities are `(creator_account_id, chat_id)` and `(creator_account_id, message_id)`. Installation, stream, event, sequence, and acquisition origin are provenance and deduplication fields, never canonical keys.

### Deterministic merge

- Identical material is a no-op and allocates no new source transition.
- A full chat replaces a placeholder; a placeholder never replaces a full chat.
- For full chats, Brain rejects a different platform identity. It updates the stored name only when the upstream `updated_at` advances. This timestamp measures chat activity, so a different name at the same time does not establish a newer name. Brain accepts the delta or snapshot and keeps the saved name.
- Brain replaces unpaired UTF-16 surrogates throughout each incoming Agent record with U+FFFD. It maps valid UTC times in year 0 to the start of year 1 only for the site's chat update and message send times. Other timestamps and delivery constraints retain their normal checks.
- A message ID binds the chat. Another chat is an invariant failure. The Agent sends messages as deltas, including during a history read. If the text, sender, sent time or direction differs in the same chat, Brain keeps the first version, accepts the delta and records one `stored_version_kept` conflict for the message. The conflict contains hashes instead of either version. Observation metadata alone does not create a conflict. The repository's separate snapshot merge for message bodies requires the same sender, sent time and direction and marks only a difference in wording.
- Unknown deletes create tombstones. A repeated delete is a no-op unless it removes a live row, including a later creator import. Historical observations cannot revive tombstones.
- Passive and signer origins never determine precedence.

Agent compares a keyed tag for the latest wording to recognize repeat observations. Brain decides which text to keep. It leaves the saved message, event kind and observations intact when the content differs. For every message upsert, the event log keeps a receipt without the words. The event fingerprint still detects a conflicting retry. Message, chat and sender IDs and the original send time let a later deletion find the receipt. Chat messages and resolved quotes show the mark without changing the saved reference. Expiry, deletion and restore remove conflict records for messages they remove.

### Optional message observations

The Agent may send a bounded `observation` with each live message. The v1
record preserves the acquisition source, direction basis, direct reply
reference, reported media count, queue flag and source change timestamp.
The [adoption contract](../analytics/history-kind-adoption.md) defines the
states and merge rules. A delta has one source matching its acquisition
origin. The receipt combines observations only for the same wording.

Brain commits this evidence with its source message in `message_observations`.
Deleting the source retires its evidence. A link resolves only while both
endpoints are independently available in the same account and chat. An
observation alone cannot create a message or override a deletion barrier.
Enrichment leaves text identity, analysis revisions and coverage unchanged.
Saved-message context resolves the link again on the final authorized read.

Pausing withdraws permission to deliver work and calls the scoped provider's
pause control. The coordinator restores the decision before scheduling on
restart. Resumption requires a current account and grant. Older work stays
canceled even if resumption is immediate.

### Atomic page ingestion and coverage evidence

Agent advances an upstream continuation only after `commitPage` atomically stores normalized material transitions, sequenced evidence, the next opaque cursor, the durable job update, and outbox rows.

An inventory page may establish membership using an already committed full chat when only its display name differs at the same upstream activity timestamp. Profile labels have no independent version in this contract. Agent retains the stored label inside the page transaction rather than submitting a conflicting metadata update. This applies only to inventory jobs and requires matching chat identity, platform identity, record kind and activity time, with no other differing fields. It neither rewrites existing entities nor allocates a chat transition. Membership evidence and message jobs still commit atomically. A greater upstream version can update the label normally. Outside inventory, Agent still rejects conflicting labels at the same activity time. Brain applies its own merge rule even when a new installation has no local chat to compare.

Coverage uses typed `coverage.observed` changes for `generation.started`, `inventory.member`, `inventory.ended`, `conversation.history_started`, `conversation.head_reconciled`, and `generation.closed`. No event contains a digest or trusted completion flag.

The active generation includes the listed conversations and stored conversations outside the list, excluding deleted and imported chats. After the inventory ends and the generation closes, Brain still accepts members and evidence for this generation. A new conversation needs its own reading. It leaves the original cutoff and closing time intact.

Brain derives complete coverage from a closed generation with a finished inventory. Each member needs evidence of the start of its history and a reconciled head through `as_of`. Missing evidence makes coverage partial. A null `reconciled_through` withdraws head evidence until a successful reading replaces it. Only a chat classified as gone is excluded from the count. Its own history still needs evidence. [ADR 0044](0044-message-catch-up-and-freshness.md) describes how subsequent checks extend the proven interval.

Brain keeps the current, the last complete and the newest reading. A change to reading evidence removes the others, whole readings up to 5,000 rows and at least one at a time. Their conversations count as changed, so the removal belongs to a transaction that advances the revision. A withdrawn reading stays until a later one starts. It shows a snapshot which readings are too old to start again.

The Agent keeps only the current reading. Before it reads the next page it removes the evidence, chat jobs and lists of earlier readings in transactions of at most 100 rows. The list goes last, so an interrupted removal continues on the next run. After a contradiction a conversation waits for another extension version, also after a new reading, consent or repair. Every reading reports the refusal after its list has ended, without asking for the conversation again. The conversation then counts as unreadable and does not hold back the status of the others.

A changed head receives its own sequence. A replay sends each pending change in order.

### Bounded snapshot repair

Both programs require the `confirmed-baseline-v2` delivery contract in `agent.hello`. Both sides reject an unsupported contract before admitting a lease. Install the two versions together with a clean extension profile.

The app owns saved messages. The encrypted queue holds message bodies separately from their ordered references. Each pending message has seven elapsed days from its first local save. Repeated observations, retries and enrichment do not extend that deadline. Deletion supersedes pending text. Acknowledging a committed prefix advances the confirmed chat records and removes those queued events and bodies in the same transaction. An authenticated checkpoint can confirm a lost acknowledgement. A checkpoint ahead of the local stream is an error.

If a message expires or its complete encoded delta exceeds 512 KiB, Agent preserves its ordered identity and sends a text-free `delivery.gap` instead. Brain commits the gap and withdraws obsolete reading proof atomically. The gap cannot delete an existing message. Agent still requires a new observation or removal before claiming the affected conversation is complete.

A new stream begins at zero. An ordinary Agent snapshot describes the confirmed sequence. It sends confirmed chats followed by message tombstones, with no live messages or reading evidence. The Agent scans bounded pages and saves the cursor. Frames are at most 512 KiB. Chunks target 448 KiB and at most 100 records. One record may use at most 384 KiB. Only commit advances the checkpoint. Repeated identical chunks are safe. Omission never deletes app data. Later changes stay in the queue, including multiple versions of one message.

On reconnect the Agent resumes the matching staged upload. A replacement must identify the exact pending upload. If deletion removes it first, a new handshake establishes the checkpoint. The Agent handles the session and its following sync request in order, starting only one upload.

If a backup restores checkpoint 70 after the Agent confirmed 100, Brain records the missing interval 71–100 before requesting repair. The Agent establishes the baseline at 100 and replays 101 onward. Neither side treats a delivery checkpoint as proof of history. A refused coverage event can advance only across that one event, with a durable refusal at the receiver. Both repairs invalidate prior reading and check evidence. Brain ignores obsolete coverage through the queue position frozen at repair, while accepting pending message data. It keeps the newest missing interval of a stream and the last one that the checkpoint has passed.

Recovery retains deletion barriers, request charges and backoff. Only an authorized history read may fill a gap. The Agent checks earlier receipts again and withholds the history boundary for a conversation with known missing messages. Reaching the oldest visible page alone cannot recover a message removed at the source. If neither source nor backup has it, its text may be lost permanently. The browser does not keep a backup copy. A stopped worker cannot perform cleanup or receive confirmations.

### Canonical and projection persistence

`canonical.sqlite3` owns raw events, stream epochs/fences/checkpoints, snapshot staging and receipts, account-level canonical entities and tombstones, conflicts, coverage state, canonical revisions, durable projection work, activation intents, and Bridge revision allocation. `projections.sqlite3` owns active/building read-model generations, conversation summaries, message pages, analytics/NLP/LPG output, coverage presentation state, projection high-water marks, and the Bridge change log. **Narrowed by [ADR 0020](0020-projection-store-topology-and-activation.md): the Bridge read model keeps account analytics in `projections.sqlite3`. The analytics projection and its graph live in `analytics-projections.sqlite3`.**

Snapshot commit records projection work in the transaction that merges the staged changes. Each changed conversation gets its changed message identifiers. A chat update alone carries an empty list. A chat tombstone removes the whole conversation. Message and chat tombstones fence reads until both slots have applied the erasure. An unchanged snapshot queues nothing. Coverage evidence refreshes the named conversation, or all summaries for generation start, inventory close and generation close. An activation removes completed work that both slots hold, up to 1,000 rows at a time. The full replay of a deletion stays until the deletion is complete.

A restore supersedes the saved inbox activation and queues a rebuild from the restored canonical data. A committed projection ahead of canonical authority cannot resume activation. Upstream tombstones follow the restored history separately from creator deletion barriers.

Without a prior canonical activation, the first build replaces both slots even if their revisions match the new account. Paired restore can resume only if the staged history has invalidated saved activations and queued a fenced rebuild for every positive account revision.

Snapshot staging accepts identifier-only tombstones across a creator deletion barrier. The barrier excludes covered content during staging and canonical merge. An effective deletion updates the upstream marker and queues erasure together. Restore applies the current deletion records before making restored data available.

Projection rows are account-scoped and stored in exactly two slots. Canonical activation identifies the visible generation, which deterministically resolves to one slot; every read-model query includes that slot. Projection work is replayed in bounded batches into the other slot while the activated slot remains readable. Migration fills a missing second slot in the migration transaction. An initial build populates both slots. A later explicit rebuild keeps the prior generation readable until activation and then refreshes the standby before completing the reseed. Ordinary replay starts at the build slot’s own projected revision. Canonical work records the affected message identifiers until both slots have applied them. Erasure removes the affected rows in both slots in one projection transaction. Only canonical activation can advance the visible read revision. Committing the building slot does not expose it. Canonical activation switches visibility to the committed generation, after which the former active slot becomes the next building slot. After a crash before activation, the prior valid generation remains readable unless erasure or restore has fenced it. Restart completes activation without a third slot. An activation removes the records of earlier ones, up to 1,000 at a time. The change log keeps the last 100 views. A reader further behind reads its page again. Each activation is followed by a fresh `state.snapshot`.

### Message expiry and deletion

The retention pass uses the original source instant in UTC, including microseconds. The working purpose lasts 90 days for new accounts. Migration 0050 preserves the 30-day period for existing accounts. A finite archive purpose lasts for its configured period. A valid indefinite purpose remains active until deletion. A message expires as soon as no purpose remains valid, including at the exact limit. An explicit deletion in a delta or snapshot removes the saved words immediately. The same transaction removes staged copies and invalidates dependent results. An omitted message is not a deletion. Migration 0047 removes previously hidden messages and strips message bodies from earlier delivery receipts.

From that instant the inbox, its search, saved data and the archive export leave the message out, whether or not the pass has removed it. While the replay of a pass waits, the time of that pass counts instead of an earlier clock. An expiry therefore does not withhold the inbox, and an inbox that only waits for the replay of expired messages counts as current. Creator and upstream deletions withhold it until the activated generation has applied the erasure. A pass that fails for one account goes on with the others and is not complete. Analytics starts after the first complete pass and is unavailable after an incomplete one.

Expiry and deletion of one message permanently exclude its identifier from ordinary delivery. Deletion of an account, conversation or participant excludes messages sent up to and including the deletion. The cutoff is the latest of the deletion time, the previous cutoff for this scope, send times in the store and the start times of removed imports. Compare exact UTC instants. A missing time is covered. A whole-second timestamp in the deletion second is covered. A fast local clock can exclude later messages until the source clock catches up.

Ordinary deltas, snapshots, history reads, replay and restore use this rule. For a deliberate import, the original send and the import itself must both be later than a matching cutoff. An individually deleted ID remains excluded even if the import claims a later date. A chat deletion notice also records the message IDs it removes so a delivery under a different chat cannot recreate them. Ordinary delivery cannot reopen that chat. Removal clears the canonical row, affected snapshot uploads and matching raw events in the same transaction. Restore keeps the greatest cutoff even if a different copy has a higher revision. An isolated backup cannot know deletions made after the copy.

Participant deletion covers that sender and their recorded chats, including outgoing messages. An explicit chat owner takes precedence. Without one, a single unambiguous inbound sender establishes the mapping. When no canonical chat exists, an uncontested full staged profile can establish the mapping before deletion scrubs that profile. At deletion, also map the participant's own ID as a chat ID unless a stored or staged profile or inbound message identifies another owner. This covers a chat that has never been stored. Preserve known mappings through subsequent deletions and restore. A different explicit owner or conflicting inbound evidence in an unnamed chat prevents a previous owner's mapping from advancing.

A new list entry must have a later update time to recreate a deleted chat. An entry without a usable time is sent as a placeholder with a null update time and never with the time of the reading. A later message can recreate a nameless chat first. Sender identity stays on the message until a list delivery identifies the chat owner. Inventory may reference a conversation left out by deletion. A history boundary at or before deletion or expiry cannot establish the start of the available conversation. Activity periods that cross a deletion have partial coverage. A participant can also have contributed to another person's chat. Until the period starts after the cutoff, report an anonymous gap across conversations without retaining new participant associations. A removed list head does not reopen a catch-up gap.

Each retained raw event owns a distinct set of references under its account, installation, stream and event identity. References include every occurrence of `message_id`, `chat_id`, `conversation_id`, `sender_platform_user_id` and `platform_user_id` at any nesting depth, using the text value from the JSON tree. Null values cannot match. A live deletion clears every matching event. On restore a barrier or a mapped participant chat removes matching events through the deletion time, including those without a usable time. A single-message barrier removes every matching event. A covered delivery retains only the redacted payload and replay metadata. Newer messages and chat updates retain content and references. References follow replacement and removal of the event. An unreadable event prevents the index from being installed.

### Canonical change record

A reader's position for one account is the pair `(epoch, canonical_revision)`. Migration 0030 assigns each existing head a fresh random epoch. Creating or deleting a head, moving its revision backwards, changing its account ID or restoring a store starts a new epoch and clears the affected stamps. A change of account ID affects both accounts.

Triggers record the latest revision for each changed scope. A conversation scope covers its chat, messages, coverage members, participant deletion mappings and removals with a known conversation. A move stamps both conversations. A conversation's stamp survives its removal within the epoch.

Account scope covers the account head, active coverage selection, coverage generations, account and participant deletion barriers, and message barriers or tombstones without a known conversation. Gaining or losing the location of a removal changes the account scope as well as the affected conversation. An account stamp covers only the account rows. Advancing the revision alone does not stamp the account.

The canonical transaction publishes pending scopes at its final revision, advancing the head if needed. Commit fails while any scope remains pending. Rollback discards both the source changes and the stamps.

`read_canonical_changes` returns the current position and the scopes changed after the supplied revision through the current head. Read the record and source in the same snapshot. A missing or different epoch, missing head or invalid revision range requires full verification before adopting the current position. An empty set means no changed scopes. Reading leaves the record intact and does not acknowledge projection work.

Latest stamps cannot reconstruct past intervals. They do not capture movement of the 90-day boundary, question cutoffs, coverage relative to `as_of` or analyzer configuration. A restore can retain the same revision, so revision alone cannot establish continuity.

### Bounded Bridge state and settings

WebSocket state contains conversation summaries, one latest-message preview, analytics, acquisition coverage, projection readiness, and live freshness. It never contains complete historical message arrays. Historical messages always use authenticated REST paging:

`GET /api/v1/conversations/{conversation_id}/messages?before={opaque_cursor}&limit={1..100}`

The HMAC-authenticated cursor binds account, conversation, projection generation, timestamp, and message ID. Stale generations return `409 cursor_stale`; exhaustion of local rows does not imply upstream completeness.

History consent and desired state use `GET /api/v1/settings/history`, `PUT /api/v1/settings/history`, and `DELETE /api/v1/settings/history/consent`. Mutation requires creator authority, CSRF protection, and optimistic `If-Match`; operators are read-only. Desired and Agent-applied revisions remain distinct.

Bridge reports acquisition coverage, projection readiness, and live freshness independently. “Up to date” requires complete acquisition, projection through the close revision, current live freshness and aligned desired and effective configuration. When only unreadable conversations remain, the interface gives their count and limits the claim to the other conversations. Account coverage remains partial. Partial analytics state their synchronized subset, range, sample size, cutoff and projection revision. Lifetime claims require complete applicable coverage.

## Security and extension packaging

The signer generation is bound to the expected platform creator identity. The extension adds observation-only `webRequest` and forbids `webRequestBlocking`, cookie APIs, debugger, native messaging, remote code, and unexpected origins. A lockfile-pinned deterministic build bundles the signer into the MV3 worker and audits the resulting artifact.

The page hook may use only the separately exported pure observations parser
and its reviewed dependencies. Build checks reject the provider, browser
host and persistence modules in page, content and UI bundles. Passive
capture does not issue additional requests to obtain evidence.

## Consequences

- Full history and repair remain bounded and restartable.
- Stream resets and multiple installations converge on one account-level canonical history.
- Coverage and analytics claims become evidence-derived and product-truthful.
- Bridge startup and WebSocket cost scale with conversation count rather than message count.
- The coordinated release intentionally resets development data and cannot interoperate with v1 peers.
- Live qualification still requires one explicitly consented platform account; deterministic tests cover all non-live Beta gates.

## Confirmation

Beta qualification requires cross-language v2 golden/invalid fixtures, merge permutations, atomic page fault injection, account-switch fencing, begin/chunk/commit restart tests, 10,000-message CI repair, 100,000-message bounded-memory qualification, exact fixture-to-render comparison, permission/remote-code audits, paging/cursor isolation tests, settings authorization/CSRF tests, accessibility checks, and one sanitized consented live multi-page read proving explicit boundaries and zero mutation requests.
