# ADR 0061: Keep analysis as rows that follow the messages

- Status: Accepted
- Date: 2026-12-24
- Amended: 2026-12-25 (the Summary reads the rows).
- Amended: 2026-12-27 (Summary during cleanup).
- Amended: 2026-12-28 (retire unused generation data by family).
- Amended: 2026-12-28 (read bounded questions from the rows).
- Amended: 2026-12-28 (use revision marks to retire old message locations).
- Amended: 2026-12-28 (retire analytics generations).
- Amended: 2026-12-30 (preserve account working periods and enforce deadlines before cleanup).
- Amended: 2026-12-29 (apply the account archive to source-linked analysis).
- Amends: [ADR 0020](0020-projection-store-topology-and-activation.md), analytics reads and storage

## Decision

`analytics-projections.sqlite3` stores one row for each analyzed message, one row for each subject and one for each mention of it. Sums per account, chat and UTC day change in the same statement as the row. These rows have no generation, publication epoch, receipt or digest. Each row carries the version of its analyzers.

One thread follows `canonical.sqlite3` after each commit. It reads the change record in the order of revisions and applies the changes in small transactions. The same transaction stores the position: the epoch, the revision and the random mark of that revision. The follower never writes to the messages file.

The stored position distinguishes the revision of the snapshot from the last revision applied in full. A process that ends in the middle of a revision does that revision again from its start. When another connection holds the file, the thread waits and goes on where it was.

The messages file keeps a random mark for each revision within the last 20,000 revision numbers. An older copy that reaches the same revision again has another mark. A follower can use the change record only if its snapshot still matches and the last revision applied in full is at least as recent as the oldest retained mark. Otherwise it retires the account's rows and starts again.

A row is found by the row number of its message. SQLite can give the number of a removed message to a new one, so whatever a number has is removed before its present message is stored. The messages file is therefore never rebuilt with `VACUUM`.

The Summary and questions open one snapshot of each file and compare positions. A reader refuses stale, expired or unverified rows. It never combines two analyzer versions. Only the message analysis package reads these tables, including during backup and restore.

A score and the entry for a message without a score leave with their source or after the 90-day processing window, whichever comes first. A deletion is acknowledged only when the rows have reached its revision.

How long a message is kept is decided in the messages file alone. A message that is due keeps its row until the removal has reached it. After a start the follower only removes rows until the first complete removal of expired messages, so it never analyzes a message that fell due while the app was closed. A pending deletion doesn't wait for that.

Averages are rounded once, from exact sums. The last decimal can differ from earlier results that combined rounded chat averages.

## Why

Building and checking a whole account for each revision made one save cost more as the account grew. Updating the affected rows keeps the work local to the change.

The rows have a file of their own, not a place next to the messages, because a damaged or deleted analysis file must not stop capture or removal. ADRs 0009 and 0019 stay as they are. The price is a second commit and a position to compare.

The code opens each file on its own connection instead of attaching one to the other. The checks for open connections before a restore or an exchange, the observation of damage and the keys all belong to one file and its connection. An attached file would escape them.

## Consequences

- A reader has to handle a refusal. A short one ends when the follower has caught up. A longer one can last while the follower retires old analysis and counts messages again.
- After a file replacement, the follower fills a new account from the newest message on. The newest periods can answer first.
- A message whose analysis fails has no row. It counts as eligible, so the coverage of the values is below 1 until the analysis works or the message leaves. It is tried again after a start and then once a day.
- Once a day, and for the first time the day after an account was added, the follower analyzes every message again and compares rows and sums. It repairs and counts a difference and logs nothing but the number. Without this a wrong sum would stay unnoticed.
- The same follower serves both persistent and temporary stores. Analysis requires permission. Erasure continues even when analysis is unavailable.
- The offline export builds a document directly from one canonical snapshot. Its generation number belongs to the file format and does not identify a stored result.

### 2026-12-25 The Summary reads the rows

The Summary and saved data read the rows. If the rows cannot answer, no other reader takes their place. Findings retain their own selection and publication rules.

An answer is put together from one state of the messages. After that the removal barrier of the account is read again, and an answer that a removal has overtaken is made again. A reader waits at most one second for rows that are behind.

The follower counts from the newest message on, so a period can be answered as soon as every message in it is counted. Until all messages are counted, `system.state` names the first UTC day from which on every message is counted, and the tone and the number of messages of each day since then. With them it names the number of removals that they reflect, and a page leaves out days that are older than a removal it knows of. It shows the others at once. It shows averages, topics and changes only when every message of its period is counted, so no value it has shown is corrected afterwards. A message whose analysis failed counts as counted and lowers the coverage.

`system.state` also carries a marker that moves with the rows. It is left out until the rows have answered once, because a marker without days means that every message is counted. A page is told of at most one change in 0.75 seconds. It reads again when the marker has moved or its period has become complete, one read at a time. Only a read that failed is repeated, after growing pauses.

### 2026-12-27 Summary during cleanup

Only the Summary and its change marker may use the rows before cleanup finishes. A removal that is still committing holds the answer, since both snapshots can still show the previous revision. Once the removal commits, matching the epoch, revision and mark proves that the rows include it. The closing check still rejects an answer overtaken by a removal.

Questions still wait for cleanup. The exception for Summary does not let a deletion acknowledgement precede erasure.

### 2026-12-28 Bounded questions

Both enabled questions use their time and conversation indexes to locate chats, including chats whose messages all failed analysis. The canonical snapshot supplies facts the rows do not store, including the sender match, event kind, history gaps and exact evidence. The follower checks removals and expiry at the end of the read. The question also verifies the source token and acquisition proof before registering evidence.

A cursor identifies the read using the revision mark, source change token, store and removal state, retained count, first expiry and coverage at the requested cutoff. These facts identify the selection without a persisted result or a publication. The [question contract](../analytics/questions.md) keeps the same definitions, limits and evidence requirements.

### 2026-12-28 Retiring analytics generations

Analytics migration 0054 removes the version tables, their indexes, triggers and views after the earlier upgrades have run. It preserves the store identity, findings and existing message rows. Free pages can serve later writes. An upgrade need not shrink the file.

Canonical migration 0046 removes the analytics publication epochs, activation intents and witness sequences. The inbox still uses its own activation records. The checks on revision marks below replace the analytics witness.

The encrypted analysis row keeps the message ID for exact ordering after UTC time, stream epoch and source sequence. Physical row numbers can be reused and need not follow message order. Account, conversation and participant references remain opaque. The ID used for ordering stays out of responses, logs and graph exports.

### 2026-12-28 Retiring old message locations

A publication used to remove old message locations. An account using rows has no publications, so those locations could accumulate. Migration 0045 removes the publication triggers and the separate record of consumed locations. During upgrade it discards marks before the last consumed revision of the same epoch. Marks at and after that revision still identify the same snapshots.

When a writer commits changes, it retires locations older than the oldest retained mark in that account. The work is bounded by the number of stamps the transaction publishes, with a minimum budget of 64 so small writes can clear a backlog. A large import can take several commits to clear. The same transaction keeps the latest change to each conversation, including one that has lost its last message. Readers of conversation changes still see the same set. A write in progress keeps its location until it receives its final revision.

The last applied revision can lie between marks when a writer skips revision numbers. The follower checks whether history covers that revision. If it does not, row numbers and stream positions alone cannot prove that the messages have the same content. The follower retires the old rows and missing entries in bounded groups, keeping reads closed through restarts and further file changes. Registration then starts the account at the current mark. The Summary marker also includes that mark so a different history at the same revision and message count triggers a new read.

### 2026-12-29 One archive for messages and analysis

The canonical account policy in `app/persistence/retention.py` decides source eligibility. With the archive off, new accounts keep up to 90 days of messages for month-to-month comparisons. Accounts created before migration 0050 retain their 30-day working period, including after restore or turning the archive off. Analysis has a 90-day ceiling. A missing source can end a result earlier. Existing message archives keep their chosen period and the same analysis ceiling. The release gate stays closed by default. Opening it makes a shared choice available. Installing an update or opening the gate alone never enrolls an account.

A confirmed shared choice applies to both the source and its eligible analysis. A year is 365 elapsed days. A finite period excludes the exact boundary, measured from the UTC send instant. No time limit means no scheduled expiry. Readers must still enforce deletions, analysis exclusions and the current policy before serving a result. A longer choice cannot revive expired data. Under the account write lock, finish retiring overdue sources under the old period before applying the longer one. Imports, reads and analysis enforce the earlier of the message and result deadlines even between cleanup passes.

Keep the links needed to find a subject and its sources. Working scores, preview inputs and temporary results can end sooner. A question can read retained evidence beyond the score window. This avoids keeping a score for every old message or running the full analyzer at question time. The policy revision participates in read validity. It does not identify a different analyzer.

## Related

- [ADR 0009](0009-local-first-topology-and-persistence.md), [ADR 0019](0019-encrypted-local-persistence.md), [ADR 0020](0020-projection-store-topology-and-activation.md)
- `app/analytics/message_analysis/`, `app/analytics/sql/0053_message_analysis.sql`, `app/persistence/sql/0040_canonical_revision_marks.sql`
- `app/persistence/sql/0045_change_location_history.sql`
