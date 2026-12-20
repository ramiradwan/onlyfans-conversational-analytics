-- Keep descriptive evidence outside text revisions and derived-work triggers.
-- The source owns its observations. A target need not be present.
CREATE TABLE message_observations (
    creator_account_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    observation_json TEXT NOT NULL CHECK (length(observation_json) BETWEEN 1 AND 512),
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (creator_account_id, message_id),
    FOREIGN KEY (creator_account_id, message_id)
        REFERENCES account_messages (creator_account_id, message_id) ON DELETE CASCADE
) WITHOUT ROWID;

CREATE TRIGGER message_observations_retire
AFTER UPDATE OF is_deleted ON account_messages
WHEN NEW.is_deleted=1
BEGIN
    DELETE FROM message_observations
    WHERE creator_account_id=NEW.creator_account_id AND message_id=NEW.message_id;
END;
