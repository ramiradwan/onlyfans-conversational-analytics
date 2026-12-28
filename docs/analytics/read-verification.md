# Check the source of a result

## Source changes

The canonical store replaces an account's change token when its messages, chats, revision, tombstones or deletion scope change. The token can invalidate an earlier observation. It grants no access to the data.

A [question](questions.md) uses the current message and analysis snapshots. Its cursor binds the revision mark, source change token, retention window and coverage. A change to reading progress can invalidate a result even when the messages did not change. The reader checks progress again before returning the result.

The startup state describes whether the analytics store is open. It cannot certify a particular answer. The Summary checks its own snapshot and reports which days have been counted. A client omits days that have not yet caught up to the latest removal it knows about.

The application recomputes an account's startup state while a page is listening and sends changes to that page. It reads readiness from the existing store owners. Closing the scheduler makes analytics unavailable.

The program accepts a page's connection as soon as it answers requests, also before the inbox is open. After `bridge.session` it sends a `system.state` from memory, and another one on every change and at least every five seconds. These states leave out the analysis state when only the checks can tell it. Until the inbox is open, every other message of the page gets a `pre_handshake` error that allows another attempt, and nothing is read or changed for it. The page sends none before that.

The first inbox list does not wait for the checks. The connection sends a `system.state` with an inbox that is `ready`, and then the list, once. An inbox that closes in between sends its list when it is open again. The next `system.state` brings the analysis state when the checks have answered. Until then, a page that reconnects keeps the analysis state it knew, or `starting` if the number of removals has changed. An inbox that opens during the checks is reported at once, with the last analysis state.

Every list, and every `system.state` once the message store is open, has the number of removals counted before it was read, the conversations that lost messages, each with the number of its last removal, and the number of removals after which these names are complete. The state goes out at once, also while a list is being read, whoever removed the messages. While a committed removal still awaits its count, the startup state is withheld from new and returning pages. A state already selected for delivery can precede a later removal. A page checks message text against the latest removal count it has received. It compares the newest number and names it has with the number of its own last list, search result or page of messages, so the program does not need to know which of them the page used. If the names do not reach back that far, every conversation can have lost messages. A list row, a found row and an open conversation that lost messages keep their place without their text until they are read again. A conversation that lost nothing stays as it is.

An inbox that opens again and every removal bring a new list. The connection keeps the number of the last list that it sent. While that number is behind, every change and every repeated state ask for another list. A list or a search answer that an expiry overtook during its read still goes out, the list with its earlier number, and another list follows. Otherwise a long expiry would hold back every list. A list, a change or a search answer that waits to be sent while messages are removed is dropped. The connection stays, and brings a new list. A list whose read was refused or failed comes in the same way. While the session is being checked, only the newest list, change, search answer and state of each kind wait. One check covers all that waited for it.

A page has no other source for these states. It asks for them over HTTP neither at the start nor after a lost connection, and tries the connection again after a tenth of a second, give or take a half, then after twice as long each time, and at least every two seconds. `GET /api/v1/startup/readiness` remains for clients without a connection.

A page that advertises `bridge.heartbeat` learns in `bridge.session` at which interval the program sends an empty `bridge.heartbeat`. No check, read or waiting state holds a heartbeat back, only the connection itself can, so a slow answer doesn't look like a lost connection. The page counts any message as a sign of life. After three intervals without one it says that it is reconnecting, keeps what is on the screen and tries a new connection. A list, a state or a checkpoint that comes late never ends a connection. When the program stops serving a page, it also closes the connection, and gives up after two seconds if that isn't possible. The close code 1012 means that the program stops, and the page then empties itself.

`retrying` beside an `unavailable` analysis state says that the program tries again by itself. A refused read says the same with `Retry-After`. Without it, only a restart of the program can help.

After a deletion or expiry commits, the Summary can answer from current analysis rows even while the saved report waits for cleanup. If the rows lag, the read still waits at most one second. A page that had to wait for a new marker receives it when the rows catch up. The saved report keeps its separate readiness check.


Each deletion changes the removal count. A page learns about the change even when cleanup finishes between two updates.

The state of the saved report is separate from both. It waits for the open store and for unfinished removals, independently of the message count. The names in a state reach back over at most 64 removals and 100 conversations, and not beyond a removal whose conversations are unknown. When a state brings a new number and its names do not reach back to the number that the page knew, the page withdraws all results that can hold a removed message, also the Summary and open questions. The [report contract](../adr/0057-optional-local-nlp-contracts.md#2026-12-23-one-fans-subjects-during-removals) describes what a client may keep.

A page that advertises `text_analysis.heads` also gets a marker in `storage.text_analysis`. It is a hash over what the text-analysis answers are read from: the account's mode, its saved requests and previews, the access they need, and how many of the known times at which one of them ends have passed. Every commit to one of these stores checks it, and one timer waits for the next known time. The page reads again when the marker differs from the one it knew, also after a lost connection. After a fault or without an answer it repeats the read with a delay growing to 30 seconds. A refusal isn't repeated, because it ends with a change of the marker or with a new connection.

## Bounded reply selection

The reply query selects one message within the requested period and all messages tied at the latest retained timestamp through the analysis cutoff. It does not load every message in each selected conversation.

A canonical date index performs the coarse selection. Exact timezone-aware comparisons preserve inclusive starts, exclusive ends, source expiry, cutoff boundaries, and microsecond ties. A later reply outside the selected date range remains relevant. Large tie sets still exhaust the record budget rather than being silently truncated.

This reduction applies to the canonical adapter's inferred ordering and unknown event kinds. It does not infer that an unknown event is a human message. Pricing keeps its separate selection and quality gate. Query record and execution-time limits are unchanged.

## Verification

The source and paging tests exercise ties, late replies, deletions and reading progress. See [continuous processing](continuous-processing.md) for restart and expiry checks and [ADR 0061](../adr/0061-analysis-rows-that-follow-the-messages.md) for the read conditions.
