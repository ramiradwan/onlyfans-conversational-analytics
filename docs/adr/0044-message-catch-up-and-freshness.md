# ADR 0044: Message catch-up and freshness

Status: Accepted

- Amended: 2027-01-01 (remove finished checks, earlier report receipts and old counters, report a refused conversation in every reading).
- Amended: 2026-12-27 (resume checks and extend coverage per conversation).

## Context

Passive ingestion establishes when activity was observed. It cannot establish that capture remained uninterrupted. A durable gap boundary is required before an account can claim current message coverage.

## Decision

The canonical database owns a per-account observation ledger, leased checks and daily request counters. A closed history generation with a finished inventory seeds an open gap at its original `as_of`. This includes the time spent reading history. An account without that baseline remains never checked. A new check removes up to 100 finished ones. The first report of a UTC day removes the counters of earlier days and all earlier receipts. A report repeated after that cannot count against the daily cap, because it belongs to an earlier day. At most it leads to one more check.

Session lease loss, worker replacement, observation loss, dropped captures, process restart and capture-authority changes invalidate continuity at their recorded boundaries. A channel replacement within the lease window preserves continuity. Ticket issuance and channel credential retirement are bookkeeping rather than capture-authority changes.

The authenticated companion channel accepts `capture.state.report` and `history.check.begin` using the current configuration ticket. Reports are deduplicated by worker and sequence. A runnable account with a baseline can acquire a catch-up grant at most once per ten minutes. An opted-in agent identifies the reading and receives up to 100 conversations still missing evidence. This includes stored conversations the agent has never seen.

The agent saves progress with each page. A pause, a sleeping tab, a lost connection or the daily cap suspends work. After lease expiry, renewal with the same check ID preserves the grant time and progress. A new request without that ID can replace the expired check. A change of account, consent or account epoch invalidates the work.

Catch-up completion is accepted only for the active check after its final source sequence and reconciled inventory commit. A blind check never closes a gap. An intervening epoch leaves the gap open at the pending boundary. Snapshot evidence replay has no effect on check completion or the ledger.

Each catch-up starts at the later of the reading cutoff and the last confirmed time, with the skew margin applied. It scans the entire list, follows active conversations back to that boundary and checks stored conversations omitted from the list. The agent reports omitted chats, including a separate count of those left to the history reader. Only the remainder need reconciliation records from the check. The app checks the list and omission counts against the smaller number of complete chats at grant and at closure. A named head still missing from the store without evidence of removal keeps a gap open.

Only a finished catch-up for the matching reading that reports the omitted count, including zero, can extend `confirmed_through`. It proves coverage through two minutes before its original grant for conversations with their own evidence. A blind catch-up can establish that proof. Without a gap, a catch-up replaces the next hourly check after a day without a completed catch-up.

If a conversation page fails, the agent withdraws that conversation's head evidence, records the earliest interval still needed and continues the check for the other conversations. Rate limits pause work. A list failure leaves the check incomplete. The history reader owns retries, starting at the newest page. After four quick failures it backs off from four minutes to a day. Only repeated 404 or 410 responses on that conversation's own pages qualify it as gone. A material contradiction waits for a new agent version. Until then every reading reports it again without asking for the conversation. A successful reading restores the head.

An hourly canary evaluates stored heads and newly inserted probe messages, excluding heads newer than two minutes before its grant. A mismatch reopens the gap at its last closure. Optional `ingest.delta.check_id` attributes inserts only to the named account's active check. Missing, unknown, finished and foreign check identities never prevent canonical ingestion and never attribute inserts to a canary. Overlapping canonical messages remain no-ops.

The status precedence is paused, checking, never checked, behind and current. Checking requires an open gap and a valid lease. Current requires live observation, a closed gap, no unfinished recovery and no failed check awaiting completion. A routine check alone leaves the status current. If only unreadable conversations remain, the status applies to the others and reports the count. Conversations classified as gone do not count.

Only bridges advertising `state.catchup_freshness` receive its snapshot field and replacement delta. Bridges also advertising `state.catchup_freshness.v2` receive the proven time and unreadable count. Older bridges see incomplete coverage as behind. Session and heartbeat shapes remain unchanged. Live freshness and readiness use this status only for accounts whose latest agent advertises `history.catchup.v1`.

Transport bindings sequence published state revisions so observation-only replacements can accompany projection snapshots. Canonical and projection revisions retain their existing meanings. Diagnostics expose aggregate daily counters without account identifiers.

## Consequences

Observation reports expire after 90 seconds. Defaults permit 1,000 automatic pages per account per UTC day, leases of 300 seconds and grants of at most 200 pages. Catch-up uses a 15-minute skew margin. Initial-history pacing is unchanged.

The extension and frontend contracts accept these shapes. Their producers and consumers are delivered separately. Existing strict bridges receive their original field sets.

## Validation

The ledger tests exercise trigger boundaries, grant preconditions, blind and stale epochs, cap suspension, lease expiry, canary evidence, source fencing and replay. A simulated day rotates the same worker's channel every 900 seconds and permits only 24 scheduled checks, including the daily catch-up. Mutation controls demonstrate that unsafe closure, attribution and negotiation rules fail these tests.
