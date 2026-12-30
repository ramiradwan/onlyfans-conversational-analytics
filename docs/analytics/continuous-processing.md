# How analysis follows messages

A save commits the messages and a record of what changed in one transaction. A notification wakes the follower. The follower checks the saved position even when a notification is lost. A reader never starts a rebuild.

## What a result covers

A change can arrive while a reader is working. The reader opens a snapshot of each database and checks the account, history, revision and revision mark. The Summary shows its available dates as the initial count works backwards. It withholds values until it has counted the requested period. A failed analysis lowers coverage. The follower retries failures on restart and during the daily check.

Questions use the same positions and their own work and time limits. They check progress and source evidence against the messages. A later page has to match the first page's snapshot. A removal that overtakes the read invalidates the answer.

## Restart and deletion

The follower saves its position in the same transaction as its updates. When replay is possible, it reads the changes since its last complete revision. A message can reuse the row number of a deleted message. The follower first removes the old contribution, then adds the current one if it is eligible.

After a file replacement or a gap beyond the retained marks, the follower retires unverified rows in bounded groups before counting again. Two copies of a file can reach identical revision numbers and message positions with different content. A matching count alone cannot establish that the rows belong to the current messages.

The message store decides when a source and its analysis expire. With Archive off, new accounts keep messages for up to 90 days from sending. Existing accounts keep their 30-day working period. Analysis that needs a source ends when that source expires or after 90 days, whichever comes first. After an explicit shared archive choice, source links can follow a longer period or have no time limit. Working scores still cover at most 90 days. The follower can erase data without permission to analyze new messages. The application waits for erasure before acknowledging deletion.

## Independent findings

A task result can change a report without changing a conversation. The existing scheduler services the affected account. It can recover missed notifications from durable work and periodically reconcile a store after restart.

The canonical transaction records the affected scope and advances the change revision. A separate safety revision invalidates unsafe reads even if maintenance stops. The queue tracks execution work independently of report maintenance. The report writer replaces affected rows and records a cut in one analytics transaction. Only then can it acknowledge captured changes. Concurrent replacements remain outstanding. If the store identity changes, the account needs reconstruction.

The browser reads `/api/v1/insights/findings/publication` and uses the returned publication ID for findings, literals, recurring mentions and evidence. The subjects of one fan come from the current publication and name it in the response. A change event only prompts an authenticated read. Until a complete, eligible report is available, the client cannot substitute a graph result or another account's report. See [ADR 0057](../adr/0057-optional-local-nlp-contracts.md) for admission, retention and recovery.

## Verification

The [storage decision](../adr/0061-analysis-rows-that-follow-the-messages.md) explains the position checks. The regression tests in `tests/test_message_analysis.py` and `tests/test_message_analysis_reads.py` cover recovery, expiry and reads. Compare settled results with the independent whole-account calculation, including ties and the last deletion. Measure startup and concurrent writes in the packaged app separately from the time spent in a query.
