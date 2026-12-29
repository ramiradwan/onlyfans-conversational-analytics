<!-- CODE-VERIFY: Check evidence.py, evidence_context.py, evidence_contracts.py, canonical_source.py, query_contracts.py, and tests/test_analytics_evidence.py before editing lookup or lifecycle claims. -->

# Resolve an analytics source

`EvidenceResolver` binds a question or report reference to one saved message. The [context route](question-endpoints.md) opens the message and checks its surroundings in one request. It runs no classifiers.

The [question contract](questions.md) defines evidence semantics. The [question service](question-service.md) owns query scope and projection freshness.

## Register and resolve

Use the authenticated runtime policy for each registration, read and account clear. The session determines the account.

A query adapter reads its selected source through `read_evidence_message` and creates a reference with `EvidenceMessage.reference`. During an approved question, these lookups share the bounded canonical connection that the gateway holds for the question. Standalone resolution makes its own canonical reads. The revision check against the selected query snapshot, deletion barriers, SQL budget/progress handler, and final source-currentness checks are unchanged. The digest covers account, native identifiers, text, sender, direction, event time, stored content hash, upstream update time, and source-order metadata. The account revision is a separate reference field.

Call `bind(policy, reference, location, valid_until=...)` before returning the reference. Pass the earliest expiry of every input needed by the finding. Binding rechecks the supplied version; it must not create a new version to justify an old finding.

`read_context` holds the original registration across selection and verification. Question reads check the source snapshot twice. Report reads also require a matching publication. Each displayed message must pass the final version and expiry checks. Before returning, the reader checks that the original registration still exists.

`analytics-evidence-context.v3` identifies the quote by `items[anchor_index]`. The reader uses the current chat record and the inbox's name fallback for `conversation_title`. The `location` fields identify the conversation and message for local navigation. They confer no access. An optional [reply target](history-kind-adoption.md) identifies a message in the list or supplies a separately checked original.

## Refusals

Deleted records, message/chat tombstones, account/conversation/message/participant deletion barriers, and retained participant deletion scopes prevent resolution. Parent conversation deletion also prevents access. An analysis exclusion also blocks evidence while leaving the source available for ordinary reading. Apply the current account policy to the source send time, independently of the question cutoff.

A missing or changed source, invalid span or failed verification returns no message text or chat name. The reader can omit optional context when the lookup exceeds the record budget or the response would exceed 1 MiB. It must still verify the quoted message.

The final canonical read is the source validation point. It does not retract text already delivered before a later deletion. Callers must invalidate displayed results on account or revision changes.

## Locator lifetime

The process-local cache holds identifiers, version information and deadlines for up to 4,096 references by default, with a configurable ceiling of 32,768. It holds no message text. A locator expires after 15 minutes or earlier input expiry. Reading it never renews the deadline. Restart, eviction, or expiry requires rerunning the question.

Call `clear_account` during account-switch and deletion handling, and `expire` from local maintenance. Clearing fences pending bindings and reads. Binding and resolution also remove expired entries. There is no new persistent lookup database or maintenance thread.

## Bounded reads and spans

Each canonical lookup uses the account/message primary key and checks the parent conversation. Database progress callbacks propagate cancellation and the remaining processing timeout. The gateway refuses a caller-supplied snapshot connection because it cannot establish live state.

Selection and verification share one work and time budget. Messages exceeding 65,536 code points or 262,144 UTF-8 bytes are unavailable through this surface, without changing canonical data. Native identifiers are limited to 512 characters.

Source spans use Unicode code-point offsets into the exact text version. `browser_span` converts them to UTF-16 code-unit offsets for browser strings. Empty message text is valid. An out-of-range span is unavailable rather than silently clipped.

## Verify

```powershell
python -m pytest tests/test_analytics_evidence.py tests/test_evidence_context.py tests/test_analytics_question_service.py tests/test_analytics_question_contracts.py
```

The evidence tests exercise encrypted canonical storage, exact source text, version changes, deletion barriers, expiry, account isolation, cache limits, concurrent invalidation, and indexed query plans. They do not establish classifier quality, HTTP activation, or laptop capacity. The question runtime connects locator lifecycle as described in the endpoint guide.
