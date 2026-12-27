<!-- CODE-VERIFY: Check pipeline.py, test_readiness_identity.py, source_tokens.py, canonical_source.py, query_reply_source.py, query_publication.py, graph_privacy.py, and the source-token and query-metadata migrations before changing claims. -->

# Verify sources without repeating unchanged work

Canonical identity remains a digest of the complete canonical account document. The source-token cache reuses only that scalar identity, not messages, graph results, or authorization decisions.

## Source changes

The canonical database replaces an account's token when its messages, chats, canonical revision, tombstones, deletion barriers, or participant deletion scopes change. Updates cover the old and new account when a record moves. Rollback also rolls back token changes.

The gateway verifies the installed tracking-trigger definitions when the schema changes. Missing or altered definitions disable caching. Identity lookup requires the same account, source token, canonical revision, and schema. A content edit invalidates reuse even when it does not advance the canonical revision or update the message's stored hash.

Each gateway instance keeps at most eight entries for 60 seconds. Entries contain an opaque account key, token, revision, schema number, and content digest. No input text or native conversation/message identifiers are retained. Expired entries are removed on the next cache operation. Reads do not extend their lifetime.

Build-time cache misses scan canonical content. Question requests require a prepared identity: a missing or expired entry returns the existing preparing state instead of scanning inside the request budget. Missing source tracking reports an error. A supplied database connection always reads its own transaction and never uses this cache. Questions still check concurrent canonical changes and recheck the publication witness before returning.

A full source scan can mint a process-local HMAC proof bound to that exact identity and source token. Long build and publication paths re-read the current token before reusing the scanned digest. A matching proof refreshes the normal identity-cache entry without rescanning content; restart, missing tracking, invalid proof, or a changed token uses the existing scan or changed-source path. The optional post-publication refresh does not undo publication if it fails.

The cache does not authorize a build, make a stale generation readable, or bypass source expiry. Startup, periodic upkeep, and requested recovery prepare identities through the existing bounded scheduler executor. A separate owned timer keeps preparation running while projection verification is slow; it adds no thread pool and cannot declare a publication ready. An unchanged current publication needs identity preparation, not another rebuild.

Readiness checks compare canonical identity again after stored-generation verification. A changed identity prevents a ready result. Scheduler preparation independently rescans entries with at most 30 seconds remaining, leaving an unexpired identity usable while the scan runs. The new scan gets the unchanged 60-second lifetime only after cancellation checks and a fresh source-token check outside its read snapshot. Concurrent preparation is serialized, and waiting and scanning stop when the scheduler closes. Ordinary reads do not renew entries.

These checks decide whether a publication is current. The account's startup state is separate. While analysis work is pending or its last attempt failed, that state is `ready` if the saved publication passes the first checks of the supported account-wide summary read. Assembly, the closing checks and the fallback are left out. After a no, the state in memory stands. While the [analysis rows](../adr/0061-analysis-rows-that-follow-the-messages.md) answer the Summary, the state is `ready` as soon as their file is open, and the Summary says itself which days aren't counted yet. The days that are counted carry the number of removals that they reflect, and a page leaves them out while that number is lower than the one in its startup state.

One owner works out the state of an account, and only while somebody listens to it. Whatever changes something that the state is made of asks it to look again, and a listener hears of a state only if it differs from the last one. The checks run once per account, for its connected pages and for requests that wait for the answer. A yes stands for fifty times as long as the checks took, at least a tenth of a second and at most two seconds, and then they run again without another change. A no stands until something changes. Checks that failed or found no room are neither, so they run again after the same time as a yes, and the state in memory stands until then. An edited message with a new chat makes the Summary refuse, and nothing in memory shows that, so the state can stay `ready` until the yes ends. Two seconds is below the page's three-second grace. The Summary read checks for itself, so nothing outdated is handed out in that time.

The program accepts a page's connection as soon as it answers requests, also before the inbox is open. After `bridge.session` it sends a `system.state` from memory, and another one on every change and at least every five seconds. These states leave out the analysis state when only the checks can tell it. Until the inbox is open, every other message of the page gets a `pre_handshake` error that allows another attempt, and nothing is read or changed for it. The page sends none before that.

The first inbox list does not wait for the checks. The connection sends a `system.state` with an inbox that is `ready`, and then the list, once. An inbox that closes in between sends its list when it is open again. The next `system.state` brings the analysis state when the checks have answered. Until then, a page that reconnects keeps the analysis state it knew, or `starting` if the number of removals has changed. An inbox that opens during the checks is reported at once, with the last analysis state.

Every list, and every `system.state` once the message store is open, has the number of removals counted before it was read, the conversations that lost messages, each with the number of its last removal, and the number of removals after which these names are complete. The state goes out at once, also while a list is being read, whoever removed the messages. While a committed removal still awaits its count, the startup state is withheld from new and returning pages. A state already selected for delivery can precede a later removal. A page checks message text against the latest removal count it has received. It compares the newest number and names it has with the number of its own last list, search result or page of messages, so the program does not need to know which of them the page used. If the names do not reach back that far, every conversation can have lost messages. A list row, a found row and an open conversation that lost messages keep their place without their text until they are read again. A conversation that lost nothing stays as it is.

An inbox that opens again and every removal bring a new list. The connection keeps the number of the last list that it sent. While that number is behind, every change and every repeated state ask for another list. A list or a search answer that an expiry overtook during its read still goes out, the list with its earlier number, and another list follows. Otherwise a long expiry would hold back every list. A list, a change or a search answer that waits to be sent while messages are removed is dropped. The connection stays, and brings a new list. A list whose read was refused or failed comes in the same way. While the session is being checked, only the newest list, change, search answer and state of each kind wait. One check covers all that waited for it.

A page has no other source for these states. It asks for them over HTTP neither at the start nor after a lost connection, and tries the connection again after a tenth of a second, give or take a half, then after twice as long each time, and at least every two seconds. `GET /api/v1/startup/readiness` remains for clients without a connection.

A page that advertises `bridge.heartbeat` learns in `bridge.session` at which interval the program sends an empty `bridge.heartbeat`. No check, read or waiting state holds a heartbeat back, only the connection itself can, so a slow answer doesn't look like a lost connection. The page counts any message as a sign of life. After three intervals without one it says that it is reconnecting, keeps what is on the screen and tries a new connection. A list, a state or a checkpoint that comes late never ends a connection. When the program stops serving a page, it also closes the connection, and gives up after two seconds if that isn't possible. The close code 1012 means that the program stops, and the page then empties itself.

`retrying` beside an `unavailable` analysis state says that the program tries again by itself. A refused read says the same with `Retry-After`. Without it, only a restart of the program can help.

After a deletion or expiry commits, the Summary can answer from current analysis rows even while the saved report waits for cleanup. If the rows lag, the read still waits at most one second. A page that had to wait for a new marker receives it when the rows catch up. The saved report keeps its separate readiness check.

A deletion fence for a generation, a storage failure or a closing scheduler is reported without waiting for running checks. The scheduler owns their workers, takes no request slot for them and waits for them when it closes. A deletion changes the number of removals, so every connection sends a state for it, also when the deletion is already over. A deletion's inbox replay does not hold the analysis state.

The state of the saved report is separate from both. It waits for the open store and for unfinished removals, never for a build or for these checks. The names in a state reach back over at most 64 removals and 100 conversations, and not beyond a removal whose conversations are unknown. When a state brings a new number and its names do not reach back to the number that the page knew, the page withdraws all results that can hold a removed message, also the Summary and open questions. The [report contract](../adr/0057-optional-local-nlp-contracts.md#2026-12-23-one-fans-subjects-during-removals) describes what a client may keep.

A page that advertises `text_analysis.heads` also gets a marker in `storage.text_analysis`. It is a hash over what the text-analysis answers are read from: the account's mode, its saved requests and previews, the access they need, and how many of the known times at which one of them ends have passed. Every commit to one of these stores checks it, and one timer waits for the next known time. The page reads again when the marker differs from the one it knew, also after a lost connection. After a fault or without an answer it repeats the read with a delay growing to 30 seconds. A refusal isn't repeated, because it ends with a change of the marker or with a new connection.

## Bounded reply selection

The reply query selects one message within the requested period and all messages tied at the latest retained timestamp through the analysis cutoff. It does not load every message in each selected conversation.

A canonical date index performs the coarse selection. Exact timezone-aware comparisons preserve inclusive starts, exclusive ends, source expiry, cutoff boundaries, and microsecond ties. A later reply outside the selected date range remains relevant. Large tie sets still exhaust the record budget rather than being silently truncated.

This reduction applies to the canonical adapter's inferred ordering and unknown event kinds. It does not infer that an unknown event is a human message. Pricing keeps its separate selection and quality gate. Query record and execution-time limits are unchanged.

## Projection metadata and hashing

Question reads use a small generation-bound metadata row instead of parsing the full projection document for its count, sequence, and earliest source time. Insert triggers derive these values from the document. Independent inserts must match it; updates and active deletion are refused. Retirement and generation deletion preserve cleanup.

Metadata insertion and its independent binding check use the generated [validation header](document-validation.md). The header is derived by validating every JSON item without retaining the complete array parse tree. The stored document and its independent publication verification remain complete.

Graph hashing validates and encodes one record at a time in canonical order. It produces the same digest as encoding the complete JSON document. Cancellation is checked between records. Publication still validates the full graph and writes a complete generation.

## Verification

```powershell
python -m pytest tests/test_analytics_source_tokens.py tests/test_reply_source_selection.py tests/test_projection_query_metadata.py tests/test_graph_digest_stream.py
python tools/qualify_analytics_baseline.py --output $env:ANALYTICS_EVIDENCE_DIR/verified-baseline
python tools/qualify_continuous_analytics.py --messages 10000 --query-samples 100 --output $env:ANALYTICS_EVIDENCE_DIR/verified-workload
```

Output directories must be new. Run the canonical ingestion, backup, migration, and analytics regression tests because the change includes an authoritative schema migration. Report query failures separately from successful latency. These synthetic measurements do not qualify production event classification, pricing quality, constrained laptops, or installer size.


## Startup validation handoff

For unchanged active modern-v2 data, the store's initial full streaming verification
may retain a bounded `StartupVerification` result. It is not a trust envelope and
is never serialized. Question readiness consumes it once only after rechecking the
full generation row, completed publication witness, physical database identity,
all four content-stamp components, canonical identity, pipeline/configuration,
retention and cancellation. Final checks outside the original read snapshot remain.
Proofs and the final envelope are constructed before installation and installed
under one shared re-entrant proof lock. Missing, changed, expired or unsupported
handoffs use complete verification; no caller may force reuse. The original
receipt lifetime and combined eight-generation retention are unchanged. Garbage
collection can invalidate a handoff by changing the epoch; it cannot renew trust.

The optional startup trace covers child validation, repository opening, SQLite
checks, full recomputation, recovery/garbage collection and question preparation.
It records bounded spans, parent relationships, counters and uncovered time.
`cold_readiness_seconds` stays inclusive. The trace freezes its interval at readiness and is finalized only after in-flight callbacks join. Spans crossing the boundary retain their actual observed end and report only their contribution before readiness. An incomplete trace is reported as such;
telemetry failure does not grant readiness or change the product verdict.
