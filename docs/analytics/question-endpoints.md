<!-- CODE-VERIFY: Check insights.py, insights_service.py, query_runtime.py, query_reader.py, canonical_source.py, query_canonical.py, message_analysis/read.py, message_analysis/thread.py and their tests before changing route or behavior claims. -->

# Query conversations and open their sources

The insights API accepts the [closed question plans](questions.md) and returns source-linked, versioned pages. Both enabled questions read the current analysis rows and the matching saved messages. A question runs no classifiers and builds no graph.

## Routes

| Method and path | Purpose |
|---|---|
| `GET /api/v1/insights/questions` | List question availability and limitations. |
| `POST /api/v1/insights/questions` | Execute a question plan. |
| `POST /api/v1/insights/questions/evidence/context` | Open a message with its saved context. |
| `DELETE /api/v1/insights/questions/evidence` | Clear the current account's source links. |

Every route requires the existing activated, authenticated runtime. POST and DELETE also require the configured origin and session CSRF token in `X-CSRF-Token`. Account authority comes from the session. Request query parameters cannot select an account or override a plan.

POST accepts uncompressed `application/json` bodies of at most 16 KiB. Duplicate keys, malformed JSON, unsupported fields, and invalid windows are rejected without echoing the input. Body reads have a two-second timeout. Successful reads and handler failures use `Cache-Control: no-store`.

Questions return opaque source references. Send the reference and `request_version: "analytics-findings-request.v1"` to the context route. For a report reference, include the matching `expected_publication_id`. Each side of the message accepts zero to five entries via `before` and `after`. Set `include_reply` to request the original message for a reply.

The [context response](evidence.md) contains the checked text, chat name and identifiers for local navigation. Render the text as plain text. Clear results when the account or session changes. Reject any page from a different snapshot.

## Available source information

`no_later_creator_reply.v1` is executable. It inspects follow-up through the cutoff, including replies outside the selected interval. Ambiguous latest messages are undetermined, not matches. A match does not mean a reply is required.

`participant_activity_decline.v1` is available in **Analytics → Conversation questions → Conversations going quiet**. Choose a comparison time and run the question to see the earlier and recent participant-message counts. Each nonempty week has a source link where the creator can open the saved conversation. This starter question uses local message metadata and the existing question reader.

The production canonical gateway translates supported per-record client parity metadata and retains inferred ordering. Missing or unsupported kind metadata remains unknown. A later or tied unknown keeps a conversation undetermined. See the [adoption and separate question-version proposal](history-kind-adoption.md) for the bounded evidence standard and activation decision.

Coverage comes from the active acquisition generation at the question's fixed cutoff. Without an active generation it is unknown. A conversation needs a closed generation with a finished inventory, a history marker and a reconciled head through the generation's cutoff. A last completed generation and an account freshness indicator cannot substitute for this evidence.

A finished catch-up that accounts for conversations missing from the list extends proof through two minutes before its grant. Only conversations with their own evidence benefit. A canary or unfinished check cannot extend proof. A cutoff beyond the proven interval, missing evidence or retention clipping yields partial coverage. Questions about the whole account stay partial while any conversation still needs reading, even if it has no messages in the selected period.

Source identity includes the retained acquisition facts, independently of the requested cutoff. Changing a conversation's evidence changes the snapshot identity. Extending the confirmed time alone leaves stored results intact. A page cursor binds the coverage decision at its cutoff so a change that affects eligibility cannot silently change the next page. Both canonical migration histories share the coverage-token migration at version 11.

The deterministic feature cannot be advertised as a qualified no-reply list until sufficient source evidence is available. Changing that interpretation requires an explicit contract decision; the gateway must not infer missing event kinds from message text or direction.

`pricing_discussions.v1` has an implemented handler for versioned classification inputs, but production execution returns `analytics_pricing_not_qualified`. There is no request flag that enables it. Its [language-quality gate](qualification.md) requires authorized, representative held-out examples. Synthetic cases test query mechanics only.

## Read limits

Question resources admit at most two concurrent reads. The question service enforces its shared record, time, pagination, and evidence limits. SQL progress handlers and lock timeouts use the remaining request budget. Cancellation propagates when a request or runtime closes. Shutdown closes admission and waits for workers to release their read slots, including workers that still hold snapshots after their callers have cancelled.

The follower pins a snapshot of each database at the same revision. It uses time and conversation indexes to find candidates, including messages whose analysis failed. The reader checks sender identity, event kinds, tied timestamps, reading progress, removals and source versions in the saved messages. Before registering any source link it rechecks the source, removal fence, reading progress and retention deadline. If the rows have fallen behind, the reader withholds the page.

[Pagination](questions.md) checks the source digest, message count and earliest expiry. Early cleanup can change the next page even when the source revision stays the same. In that case the cursor expires.

## Source-link lifecycle

Resources keep a bounded set of account bindings. A principal switching accounts clears the previous account's locators. Each read checks expiry and the saved message version. If the source changed, expired or was removed, the reader refuses the old reference. A local task removes expired links every 30 seconds. Shutdown clears all links.

## Verification

Run `tests/test_message_analysis_reads.py` for row-backed questions, cursor expiry, source changes and evidence leases. Run `tests/test_analytics_query_handlers.py` for the 36 hand-authored expected cases. Run `tests/test_analytics_query_endpoints.py` for encrypted storage, endpoint, lifecycle and source-resolution checks. The endpoint tests distinguish synthetic known event kinds from the production adapter's missing metadata.

These checks do not qualify pricing language accuracy, laptop capacity, installer size, or Cosmos compatibility. The [qualification procedure](qualification.md) defines those separate gates.
