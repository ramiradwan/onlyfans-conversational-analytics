ALTER TABLE message_catchup ADD COLUMN confirmed_through TEXT;
ALTER TABLE message_checks ADD COLUMN coverage_generation_id TEXT;
ALTER TABLE message_checks ADD COLUMN complete_at_grant INTEGER CHECK (complete_at_grant >= 0);
ALTER TABLE coverage_members ADD COLUMN unread_reason TEXT
    CHECK (unread_reason IN ('refused','gone') AND head_reconciled_through IS NULL
           OR unread_reason IS NULL);

CREATE INDEX coverage_unread ON coverage_members(creator_account_id,generation_id,unread_reason)
    WHERE unread_reason IS NOT NULL;

DROP TRIGGER canonical_change_coverage_members_update;

CREATE TRIGGER canonical_change_coverage_members_update
AFTER UPDATE OF creator_account_id,generation_id,conversation_id,history_started_at,earliest_observed_at,head_reconciled_through,unread_reason ON coverage_members
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.generation_id IS NOT OLD.generation_id OR
     NEW.conversation_id IS NOT OLD.conversation_id OR
     NEW.history_started_at IS NOT OLD.history_started_at OR
     NEW.earliest_observed_at IS NOT OLD.earliest_observed_at OR
     NEW.head_reconciled_through IS NOT OLD.head_reconciled_through OR
     NEW.unread_reason IS NOT OLD.unread_reason
BEGIN
    INSERT INTO canonical_change_requests
    SELECT OLD.creator_account_id,'conversation',OLD.conversation_id;
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,'conversation',NEW.conversation_id
    WHERE (NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.generation_id IS NOT OLD.generation_id OR
     NEW.conversation_id IS NOT OLD.conversation_id);
END;

-- An older reading could close before a newly arrived chat was counted.
-- Reconcile before the first offline read. The migration runner publishes
-- the affected conversation stamps at the next canonical revision.
CREATE TEMP TABLE missing_members AS
SELECT h.creator_account_id,g.generation_id,a.chat_id
  FROM account_coverage_heads h JOIN coverage_generations g
    ON g.creator_account_id=h.creator_account_id AND g.generation_id=h.active_generation_id
  JOIN account_chats a ON a.creator_account_id=h.creator_account_id
 WHERE g.inventory_ended_at IS NOT NULL AND a.is_deleted=0 AND a.lifecycle_origin='ordinary'
   AND NOT EXISTS (SELECT 1 FROM coverage_members m
      WHERE m.creator_account_id=a.creator_account_id AND m.generation_id=g.generation_id
        AND m.conversation_id=a.chat_id);

INSERT INTO coverage_members(creator_account_id,generation_id,conversation_id)
SELECT creator_account_id,generation_id,chat_id FROM missing_members;
UPDATE account_coverage_heads SET coverage_revision=coverage_revision+1,
       updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
WHERE creator_account_id IN (SELECT creator_account_id FROM missing_members);
INSERT INTO projection_work(creator_account_id,canonical_revision,work_kind,conversation_id,created_at)
SELECT creator_account_id,h.canonical_revision+1,'coverage',m.chat_id,strftime('%Y-%m-%dT%H:%M:%fZ','now')
  FROM missing_members m JOIN account_heads h USING(creator_account_id);
DROP TABLE missing_members;

-- A closed reading keeps its original timestamps. Only a member's own
-- evidence changes when a chat arrives, fails, or becomes readable again.
CREATE VIEW reading_progress AS
SELECT g.*,
       COALESCE(c.total,0) - (SELECT COUNT(*) FROM coverage_members m
           WHERE m.creator_account_id=g.creator_account_id AND m.generation_id=g.generation_id
             AND m.unread_reason='gone') AS total,
       COALESCE(c.complete,0) AS complete,
       (SELECT COUNT(*) FROM coverage_members m
           WHERE m.creator_account_id=g.creator_account_id AND m.generation_id=g.generation_id
             AND m.unread_reason='refused') AS refused
FROM coverage_generations g LEFT JOIN inbox_coverage_counts c USING(creator_account_id,generation_id);
