-- Existing choices were for message text only. An explicit new choice is
-- required before the account can retain analysis for the same period.
ALTER TABLE archive_policies ADD COLUMN shared_archive INTEGER NOT NULL DEFAULT 0
    CHECK (shared_archive IN (0, 1));

-- A removal limited to analysis must survive reprocessing and restore.
CREATE TABLE analysis_exclusions (
    creator_account_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    PRIMARY KEY (creator_account_id, message_id)
) WITHOUT ROWID;

CREATE TRIGGER canonical_change_analysis_exclusions_insert AFTER INSERT ON analysis_exclusions
BEGIN
    INSERT INTO canonical_change_record
    SELECT h.creator_account_id,CASE WHEN m.rowid IS NULL THEN 'account' ELSE 'conversation' END,
           coalesce(m.chat_id,''),0,0,h.canonical_revision,coalesce(m.rowid,''),0
    FROM account_heads h LEFT JOIN account_messages m
      ON m.creator_account_id=h.creator_account_id AND m.message_id=NEW.message_id
    WHERE h.creator_account_id=NEW.creator_account_id
    ON CONFLICT DO UPDATE SET pending_from=coalesce(pending_from,excluded.pending_from),inserted=0;
END;

CREATE TRIGGER canonical_change_analysis_exclusions_update
AFTER UPDATE OF creator_account_id,message_id ON analysis_exclusions
BEGIN
    INSERT INTO canonical_change_requests VALUES (OLD.creator_account_id,'account','');
    INSERT INTO canonical_change_requests VALUES (NEW.creator_account_id,'account','');
END;

CREATE TRIGGER canonical_change_analysis_exclusions_delete AFTER DELETE ON analysis_exclusions
BEGIN
    INSERT INTO canonical_change_requests VALUES (OLD.creator_account_id,'account','');
END;
