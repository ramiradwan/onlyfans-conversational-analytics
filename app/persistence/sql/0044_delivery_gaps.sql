-- A missing pending delivery advances the stream without a snapshot. Preserve
-- earlier repairs, including the binding of any upload still in progress.
CREATE TABLE ingest_recovery_next (
    creator_account_id TEXT NOT NULL,
    agent_installation_id TEXT NOT NULL,
    agent_stream_id TEXT NOT NULL,
    first_seq INTEGER NOT NULL CHECK (first_seq > 0),
    through_seq INTEGER NOT NULL CHECK (through_seq >= first_seq),
    reason TEXT NOT NULL CHECK (reason IN ('rollback', 'refused_coverage', 'expired', 'too_large')),
    snapshot_id TEXT,
    discard_coverage_through_seq INTEGER CHECK (discard_coverage_through_seq >= through_seq),
    CHECK (reason NOT IN ('expired', 'too_large') OR
           (snapshot_id IS NULL AND discard_coverage_through_seq IS NOT NULL)),
    PRIMARY KEY (creator_account_id, agent_installation_id, agent_stream_id, through_seq),
    FOREIGN KEY (creator_account_id, agent_installation_id, agent_stream_id)
        REFERENCES ingest_streams (creator_account_id, agent_installation_id, agent_stream_id)
        ON DELETE CASCADE
) WITHOUT ROWID;

INSERT INTO ingest_recovery_next
SELECT creator_account_id, agent_installation_id, agent_stream_id, first_seq,
       through_seq, reason, snapshot_id, discard_coverage_through_seq
  FROM ingest_recovery;
DROP TABLE ingest_recovery;
ALTER TABLE ingest_recovery_next RENAME TO ingest_recovery;
