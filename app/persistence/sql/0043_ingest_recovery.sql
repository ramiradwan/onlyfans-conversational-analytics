-- A checkpoint orders delivery. It is not proof that earlier messages survived
-- a restore. Keep the missing range even after delivery resumes.
CREATE TABLE ingest_recovery (
    creator_account_id TEXT NOT NULL,
    agent_installation_id TEXT NOT NULL,
    agent_stream_id TEXT NOT NULL,
    first_seq INTEGER NOT NULL CHECK (first_seq > 0),
    through_seq INTEGER NOT NULL CHECK (through_seq >= first_seq),
    reason TEXT NOT NULL CHECK (reason IN ('rollback', 'refused_coverage')),
    snapshot_id TEXT,
    discard_coverage_through_seq INTEGER CHECK (discard_coverage_through_seq >= through_seq),
    PRIMARY KEY (creator_account_id, agent_installation_id, agent_stream_id, through_seq),
    FOREIGN KEY (creator_account_id, agent_installation_id, agent_stream_id)
        REFERENCES ingest_streams (creator_account_id, agent_installation_id, agent_stream_id)
        ON DELETE CASCADE
) WITHOUT ROWID;
