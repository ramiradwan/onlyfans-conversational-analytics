# ADR 0030: Separate generation validation from whole-file integrity checks

- Status: superseded by [ADR 0061](0061-analysis-rows-that-follow-the-messages.md) on 2026-12-28
- Amended: 2026-12-14 (scope of report reads).
- Amended: 2026-12-22 (when the startup file check runs and what it verifies).

## Decision

Validate each candidate's projection, graph properties, identities, digests, counts, and endpoint closure before publication. Recheck the persisted candidate before completing local activation. Each check reads one consistent database snapshot.

Run SQLite's whole-file integrity and foreign-key checks when reconciling the store at recovery, and at startup whenever the file could have changed outside a session that validated it. A desktop start skips the checks for a history store only when the previous session of the packaged service validated or admitted that store, saw no damage in it, closed it without a journal and recorded its file identity, size and modification time as its last step, the same release starts, and the file still matches that record. The record is protected for the Windows user and names the session that wrote it. Each start writes a new session identifier into the writer lock file it holds and syncs it before it inspects any store, and it uses a record only when the record names the identifier that this start replaced. A record therefore counts for the one start after the close it describes, whatever happens to its file: it does not have to be deleted, and an older record that stays or comes back names a session that is over. A start that does not replace the identifier, a direct development start or a start of a release from before this rule, leaves the record in force for the next start that does. A store it wrote no longer matches its entry, but damage it only read is not carried over. A first start, an update or migration, a start after a session that ended without writing its record, and a changed or replaced file all run the checks. A store in which an observed statement reported damage is left out of the record, so the next start checks it. An error in the short inspection of a recorded store makes a repeat in the same start run the checks. The authentication store is checked on every start, and a record entry for it is ignored. Page authentication still covers every page a skipped store reads. What the skip gives up is finding at that start what the whole-file checks would find there: a damaged page the start does not read, which a later read reports, and an authentic but stale page that breaks the structure, an index or a foreign key, such as after a write the disk dropped during the recorded session. The next start that runs the checks finds both.

The startup file check verifies stored structure: page authentication, b-tree and index consistency, NOT NULL constraints and foreign keys. On an installation whose schema is current it does not re-evaluate CHECK constraints. SQLite enforces them on every write, no product connection disables them, and retained-state admission reads through a read-only connection, where SQLite does not evaluate them. The read-write validation that follows a migration evaluates them.

Backup validation retains its independent whole-file checks. Ordinary reads and publication do not rescan unrelated active or retired generations solely to verify one candidate.

Candidate validation explicitly checks graph endpoints and rejects child records assigned to a different account. SQL foreign keys, immutable-record triggers, source identity, completed witnesses, and publication ownership remain enforced. Physical corruption encountered by a read still fails the operation. Corruption confined to unrelated records is detected by whole-file verification, not by reading another account's candidate.

Graph records constructed and validated from stored rows can be encoded directly for their digest within that check. Public graph inputs are always revalidated. No validated object is shared across requests or retained as a trusted mutable cache.

A graph writer keeps one write connection for the duration of its lease session, separate from the heartbeat connection. Each bounded transaction renews and checks ownership before and after its writes. Successful commits need no additional wait for a heartbeat. Batch sizes can grow to a bounded maximum or shrink after slow work.

Report publication has a separate validation boundary under ADR 0057. Maintenance validates eligible contributions and derives the report inside the existing storage and recovery boundaries. A normal page reads relational rows at one report cut and verifies its displayed evidence against canonical sources. No page confers a graph validation receipt. Independent reconstruction checks the result against the retained records. Startup, recovery and backup keep the file checks above.

## Consequences

The generation and canonical digest formats are unchanged. Explicit recovery, and a start that runs the file checks, can still take time proportional to the database size. A start after a recorded normal close does not. Full-generation construction, validation, serialization, and replacement remain required.

This changes where file-wide verification runs, not which generation becomes visible. It does not grant analysis authority, extend retention, or change backup trust. It adds no dependency, database, or model.

[Generation throughput](../analytics/generation-throughput.md) describes the checks, bounds, and measurements. The publication and ownership rules in ADRs 0020, 0028, and 0029 remain in force.
