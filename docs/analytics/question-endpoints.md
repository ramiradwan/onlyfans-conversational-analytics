<!-- CODE-VERIFY: Check insights.py, insights_service.py, query_runtime.py, query_reader.py, question_connections.py, question_work.py, canonical_source.py, query_canonical.py, query_identity.py, query_publication.py and their tests before changing route or behavior claims. -->

# Query conversations and open their sources

The insights API accepts the [closed question plans](questions.md) and returns source-linked, versioned pages. With `MESSAGE_ANALYSIS_ENABLED` on, questions use the current analysis rows and the matching canonical snapshot. Rebuild requests return `503` in this mode. With the setting off, questions use the active SQLite publication and live canonical records. Neither reader runs classifiers, constructs a graph or rebuilds projections inline.

## Routes

| Method and path | Purpose |
|---|---|
| `GET /api/v1/insights/questions` | List question availability and limitations. |
| `POST /api/v1/insights/questions` | Execute a question plan. |
| `POST /api/v1/insights/questions/evidence` | Resolve a returned source reference. |
| `DELETE /api/v1/insights/questions/evidence` | Clear the current account's source links. |
| `POST /api/v1/insights/rebuild` | Request a full rebuild for the current account. |

Every route requires the existing activated, authenticated runtime. POST and DELETE also require the configured origin and session CSRF token in `X-CSRF-Token`. Account authority comes from the session. Request query parameters cannot select an account or override a plan.

POST accepts uncompressed `application/json` bodies of at most 16 KiB. Duplicate keys, malformed JSON, unsupported fields, and invalid windows are rejected without echoing the input. Body reads have a two-second timeout. Successful reads and handler failures use `Cache-Control: no-store`.

The question response contains opaque source references, not message text. Evidence responses contain the exact source text and native conversation/message identifiers for local navigation. Render that text as text, not HTML. The frontend must discard displayed results when the account or source revision changes.

Rebuild accepts an empty JSON object and no query parameters. It requires a live creator session with the account's current grants, revalidates current analysis authority before admitting bounded scheduler work and returns `202` with `{"availability":"building"}`. Repeated requests coalesce. A forced build recomputes even an unchanged source revision, while ordinary recovery can reuse a current publication. The worker rechecks analysis admission before building.

## Available source information

`no_later_creator_reply.v1` is executable. It inspects follow-up through the cutoff, including replies outside the selected interval. Ambiguous latest messages are undetermined, not matches. A match does not mean a reply is required.

`participant_activity_decline.v1` is available in **Analytics → Conversation questions → Conversations going quiet**. Choose a comparison time and run the question to see the earlier and recent participant-message counts. Each nonempty week has a source link where the creator can open the saved conversation. This starter question uses local message metadata and the existing question reader.

The production canonical gateway translates supported per-record client parity metadata and retains inferred ordering. Missing or unsupported kind metadata remains unknown. A later or tied unknown keeps a conversation undetermined. See the [adoption and separate question-version proposal](history-kind-adoption.md) for the bounded evidence standard and activation decision.

Coverage comes from the active acquisition generation at the question's fixed cutoff. Without an active generation it is unknown. A conversation needs a closed generation with a finished inventory, a history marker and a reconciled head through the generation's cutoff. A last completed generation and an account freshness indicator cannot substitute for this evidence.

A finished catch-up that accounts for conversations missing from the list extends proof through two minutes before its grant. Only conversations with their own evidence benefit. A canary or unfinished check cannot extend proof. Results behind the canonical store use the proof recorded when they were built. A cutoff beyond the proven interval, missing evidence or retention clipping yields partial coverage. Questions about the whole account stay partial while any conversation still needs reading, even if it has no messages in the selected period.

Source identity includes the retained acquisition facts, independently of the requested cutoff. A change to a conversation's evidence invalidates its prepared identity. Extending the confirmed time alone leaves stored results intact. A page cursor binds the coverage decision at its cutoff so a change that affects eligibility cannot silently change the next page. Both canonical migration histories share the coverage-token migration at version 11.

The deterministic feature cannot be advertised as a qualified no-reply list until sufficient source evidence is available. Changing that interpretation requires an explicit contract decision; the gateway must not infer missing event kinds from message text or direction.

`pricing_discussions.v1` has an implemented handler for versioned classification inputs, but production execution returns `analytics_pricing_not_qualified`. There is no request flag that enables it. Its [language-quality gate](qualification.md) requires authorized, representative held-out examples. Synthetic cases test query mechanics only. Pricing uses existing graph-topic relationships from the pinned publication. Missing graph records stay unclassified. The canonical adapter does not manufacture event kinds or language support.

## Read and publication limits

Question resources admit at most two concurrent reads. The question service enforces its shared record, time, pagination, and evidence limits. SQL progress handlers and lock timeouts use the remaining request budget. Cancellation propagates when a request or runtime closes. Shutdown closes admission and waits for workers to release their read slots, including workers that still hold snapshots after their callers have cancelled.

### Analysis rows

While the row reader is active, both enabled questions use the follower's paired read snapshots. The reader selects chats by time or conversation reference, including those with failed analyses. It reads sender identity, event kinds, latest ties, acquisition proof, removals and source versions from the pinned canonical file. It registers evidence only after checking the current source, removal fence, proof and retention deadline again. If the rows cannot answer, the request fails without starting a generation build.

A row answer carries a `source_snapshot_digest` instead of publication fields. [Question pagination](questions.md) binds the source count and earliest expiry as well. A message that leaves at the early cleanup boundary invalidates the next page even if the source revision stays the same.

### Published generations

For publications, the runtime retains at most two canonical and two analytics database handles for these reads. Each request borrows exclusive, thread-bound read leases. Leases retain no transaction, cursor, source data, publication, or result between requests. The encrypted connection configuration stays in force; every lease checks current file permissions and physical identity, including SQLite sidecars. Publication and canonical witnesses are read again within the request. Failed, replaced, or cancelled leases are discarded, and shutdown cancels and joins active owners before releasing their handles.

The scheduler prepares the exact account-content digest before questions are ready. It scans canonical content outside request budgets and rechecks the account, source token, revision, and tracking schema before caching it. A cold or expired question returns the existing preparing state and requests owned recovery. Requests never substitute an unverified stored digest or start a full-account identity scan. Source selection and result construction still use the unchanged record and time limits.

During an active question or source-link read, this background scan pauses for one millisecond after 64 records or two milliseconds of work, whichever occurs first. A record or native call remains indivisible. The scan keeps its original snapshot and cancellation checks, then rechecks the live source token before publishing the complete identity. The 60-second identity expiry remains unchanged; a pause or an incomplete scan cannot renew it.

After identity verification, indexed account/conversation queries select candidates and follow-up messages. Memory use is bounded by the record limit and the retained page candidates. SQLite's date conversion is only a coarse candidate filter; Python applies exact timezone-aware boundaries. Each continuation reevaluates the bounded scope rather than retaining source data between requests.

The adapter verifies the completed canonical witness, source digest, active generation, and configured pipeline. It extracts publication metadata without returning the full projection document. SQLite still parses that document internally. Neither metadata extraction nor connection opening has a constant-time guarantee.

The in-memory projection backend has no published-question adapter. It reports unavailable instead of silently selecting a different authority. The encrypted SQLite adapter is the production implementation. No new persistent store, model, or runtime dependency is required.

## Source-link lifecycle

Resources keep a bounded set of account bindings. A principal switching accounts clears the previous account's locators. Canonical commit notifications, Vault commands, retention cleanup, and runtime shutdown discard affected links. A local task removes expired locators every 30 seconds; reads enforce expiry immediately.

An invalid or unbound evidence reference does not request a rebuild. On the generation reader, a stale registered source or unavailable publication may enqueue recovery through the existing scheduler. Recovery still passes the licensed pipeline's admission check. Scheduling failure cannot make a refused result readable.

## Verification

Run `tests/test_message_analysis_reads.py` for row-backed questions, cursor expiry, source changes and evidence leases. Run `tests/test_analytics_query_handlers.py` for the 36 hand-authored expected cases. Run `tests/test_analytics_query_endpoints.py` for encrypted storage, publication, endpoint, lifecycle, and source-resolution checks. The endpoint tests distinguish synthetic known event kinds from the production adapter's missing metadata.

These checks do not qualify pricing language accuracy, laptop capacity, installer size, or Cosmos compatibility. The [qualification procedure](qualification.md) defines those separate gates.
