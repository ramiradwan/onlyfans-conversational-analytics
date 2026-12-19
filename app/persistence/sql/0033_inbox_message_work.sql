ALTER TABLE projection_work ADD COLUMN message_ids TEXT;
ALTER TABLE projection_work ADD COLUMN erase INTEGER NOT NULL DEFAULT 0 CHECK (erase IN (0,1));

CREATE INDEX projection_work_evidence
    ON projection_work(creator_account_id, canonical_revision)
    WHERE message_ids IS NOT NULL OR erase=1;

CREATE INDEX account_messages_live_time
    ON account_messages(creator_account_id, sent_at) WHERE is_deleted=0;
