# ADR 0061: Keep analysis as rows that follow the messages

- Status: Accepted
- Date: 2026-12-24
- Amended: 2026-12-25 (the Summary reads the rows).
- Amended: 2026-12-27 (Summary during cleanup).
- Amended: 2026-12-28 (retire unused generation data by family).
- Amended: 2026-12-28 (read bounded questions from the rows).
- Amended: 2026-12-28 (use revision marks to retire old message locations).
- Amends: [ADR 0020](0020-projection-store-topology-and-activation.md), section "Analytics projection activation", once the last step below is done

## Decision

`analytics-projections.sqlite3` stores one row for each analyzed message, one row for each subject and one for each mention of it. Sums per account, chat and UTC day change in the same statement as the row. These rows have no generation, publication epoch, receipt or digest. Each row carries the version of its analyzers.

One thread follows `canonical.sqlite3` after each commit. It reads the change record in the order of revisions and applies the changes in small transactions. The same transaction stores the position: the epoch, the revision and the random mark of that revision. The follower never writes to the messages file.

The stored position distinguishes the revision of the snapshot from the last revision applied in full. A process that ends in the middle of a revision does that revision again from its start. When another connection holds the file, the thread waits and goes on where it was.

The messages file keeps a random mark for each revision within the last 20,000 revision numbers. An older copy that reaches the same revision again has another mark. A follower can use the change record only if its snapshot still matches and the last revision applied in full is at least as recent as the oldest retained mark. Otherwise it retires the account's rows and starts again.

A row is found by the row number of its message. SQLite can give the number of a removed message to a new one, so whatever a number has is removed before its present message is stored. The messages file is therefore never rebuilt with `VACUUM`.

`read_message_analysis` is the only way to these rows. It opens a snapshot of each file and compares the positions. It refuses if the rows are behind, being retired or past their time, and it refuses a period in which rows are missing or of another analyzer version. It never answers from an earlier state and never adds up rows of two analyzer versions. Other modules don't name the tables.

A row leaves with its message, and at the latest 90 days after the message was sent. The entry of a message without a row leaves in the same way. A deletion is acknowledged only when the rows have reached its revision.

How long a message is kept is decided in the messages file alone. A message that is due keeps its row until the removal has reached it. After a start the follower only removes rows until the first complete removal of expired messages, so it never analyzes a message that fell due while the app was closed. A pending deletion doesn't wait for that.

Averages are rounded once, from exact sums. A generation averages over an account by adding up the rounded averages of its chats, so its last decimal can differ.

## Why

The present storage writes and verifies a generation for each published revision. The work for one message then grows with the account. With rows it follows the change.

The rows have a file of their own, not a place next to the messages, because a damaged or deleted analysis file must not stop capture or removal. ADRs 0009 and 0019 stay as they are. The price is a second commit and a position to compare.

The code opens each file on its own connection instead of attaching one to the other. The checks for open connections before a restore or an exchange, the observation of damage and the keys all belong to one file and its connection. An attached file would escape them.

## Consequences

- A reader has to handle a refusal. A short one ends when the follower has caught up. A longer one can last while the follower retires old analysis and counts messages again.
- After a file replacement, the follower fills a new account from the newest message on. The newest periods can answer first.
- A message whose analysis fails has no row. It counts as eligible, so the coverage of the values is below 1 until the analysis works or the message leaves. It is tried again after a start and then once a day. A generation isn't built at all when one message fails.
- Once a day, and for the first time the day after an account was added, the follower analyzes every message again and compares rows and sums. It repairs and counts a difference and logs nothing but the number. Without this a wrong sum would stay unnoticed.
- The rows are filled only while `MESSAGE_ANALYSIS_ENABLED` is on. Otherwise the thread removes the rows of an earlier run and ends.
- Generations stay in force until their last reader has moved to the rows. The step that removes them also replaces the "Analytics projection activation" section of ADR 0020: nothing is activated then, and the comparison of positions decides what a reader sees. ADRs 0027 to 0042 stay until their code is removed.

### 2026-12-25 The Summary reads the rows

While `MESSAGE_ANALYSIS_ENABLED` is on, the rows answer the Summary and the saved data. When they refuse, nothing else answers in their place. No generation is built. Those of an earlier run are retired when the analytics file opens, and their records leave one family at a time. The findings report and the subjects of a fan never used a generation and stay as they are. While the setting is off, generations answer as before.

An answer is put together from one state of the messages. After that the removal barrier of the account is read again, and an answer that a removal has overtaken is made again. A reader waits at most one second for rows that are behind.

The follower counts from the newest message on, so a period can be answered as soon as every message in it is counted. Until all messages are counted, `system.state` names the first UTC day from which on every message is counted, and the tone and the number of messages of each day since then. With them it names the number of removals that they reflect, and a page leaves out days that are older than a removal it knows of. It shows the others at once. It shows averages, topics and changes only when every message of its period is counted, so no value it has shown is corrected afterwards. A message whose analysis failed counts as counted and lowers the coverage.

`system.state` also carries a marker that moves with the rows. It is left out until the rows have answered once, because a marker without days means that every message is counted. A page is told of at most one change in 0.75 seconds. It reads again when the marker has moved or its period has become complete, one read at a time. Only a read that failed is repeated, after growing pauses.

### 2026-12-27 Summary during cleanup

Only the Summary and its change marker may use the rows before cleanup finishes. A removal that is still committing holds the answer, since both snapshots can still show the previous revision. Once the removal commits, matching the epoch, revision and mark proves that the rows include it. The closing check still rejects an answer overtaken by a removal.

The active reader determines which check applies. A follower can still be removing old rows while generations answer. In that case the Summary waits for cleanup as before.

### 2026-12-28 Bounded questions

When the rows answer, both enabled questions use their time and conversation indexes to locate chats, including chats whose messages all failed analysis. The canonical snapshot supplies facts the rows do not store, including the sender match, event kind, history gaps and exact evidence. The follower checks removals and expiry at the end of the read. The question also verifies the source token and acquisition proof before registering evidence.

A cursor identifies the read using the revision mark, source change token, store and removal state, retained count, first expiry and coverage at the requested cutoff. These facts identify the selection without a persisted result or a publication. The [question contract](../analytics/questions.md) keeps the same definitions, limits and evidence requirements.

## Related

- [ADR 0009](0009-local-first-topology-and-persistence.md), [ADR 0019](0019-encrypted-local-persistence.md), [ADR 0020](0020-projection-store-topology-and-activation.md)
- `app/analytics/message_analysis/`, `app/analytics/sql/0053_message_analysis.sql`, `app/persistence/sql/0040_canonical_revision_marks.sql`
- `app/persistence/sql/0045_change_location_history.sql`

### 2026-12-28 Retiring unused generation data

After the last generation is retired, no publication can use its version tables. The follower checks this again inside each write transaction. It clears one family of tables and restores its exact definitions, including indexes and triggers, before committing. An unexpected definition or an outside foreign key stops the clear. The store keeps its identity, findings and per-message rows.

Clearing whole trees avoids rewriting the same index pages for each group of messages. A large tree can still hold the writer longer than a small batch. The follower checks for shutdown between trees and resumes from the remaining tables. If generations are enabled again, a new publication still discards that account’s remaining versions before writing its own.

A tree clear skips row triggers. Each transaction that clears a family therefore advances the [generation content epoch](0036-validated-generation-receipts.md) once. A rollback restores the old data, schema and epoch together.

### 2026-12-28 Retiring old message locations

A publication used to remove old message locations. An account using rows has no publications, so those locations could accumulate. Migration 0045 removes the publication triggers and the separate record of consumed locations. During upgrade it discards marks before the last consumed revision of the same epoch. Marks at and after that revision still identify the same snapshots.

When a writer commits changes, it retires locations older than the oldest retained mark in that account. The work is bounded by the number of stamps the transaction publishes, with a minimum budget of 64 so small writes can clear a backlog. A large import can take several commits to clear. The same transaction keeps the latest change to each conversation, including one that has lost its last message. Readers of conversation changes still see the same set. A write in progress keeps its location until it receives its final revision.

The last applied revision can lie between marks when a writer skips revision numbers. The follower checks whether history covers that revision. If it does not, row numbers and stream positions alone cannot prove that the messages have the same content. The follower retires the old rows and missing entries in bounded groups, keeping reads closed through restarts and further file changes. Registration then starts the account at the current mark. The Summary marker also includes that mark so a different history at the same revision and message count triggers a new read.
