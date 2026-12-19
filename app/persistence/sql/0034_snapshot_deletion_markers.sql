-- A tombstone carries identifiers only and can remove a later import.
DROP TRIGGER deletion_barrier_guard_snapshot_chat_insert;
CREATE TRIGGER deletion_barrier_guard_snapshot_chat_insert
BEFORE INSERT ON snapshot_chat_records
WHEN NEW.is_tombstone IS NOT 1 AND (
    EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=NEW.creator_account_id
               AND scope_kind='account' AND scope_key='*')
    OR EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=NEW.creator_account_id
               AND scope_kind='conversation' AND scope_key=NEW.chat_id)
    OR EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=NEW.creator_account_id
               AND scope_kind='participant' AND scope_key=NEW.platform_user_id)
    OR EXISTS (SELECT 1 FROM participant_deletion_chat_scopes
               WHERE creator_account_id=NEW.creator_account_id AND chat_id=NEW.chat_id)
)
BEGIN
    SELECT RAISE(IGNORE);
END;

DROP TRIGGER deletion_barrier_guard_snapshot_message_insert;
CREATE TRIGGER deletion_barrier_guard_snapshot_message_insert
BEFORE INSERT ON snapshot_message_records
WHEN NEW.is_tombstone IS NOT 1 AND (
    EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=NEW.creator_account_id
               AND scope_kind='account' AND scope_key='*')
    OR EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=NEW.creator_account_id
               AND scope_kind='conversation' AND scope_key=NEW.chat_id)
    OR EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=NEW.creator_account_id
               AND scope_kind='message' AND scope_key=NEW.message_id)
    OR EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=NEW.creator_account_id
               AND scope_kind='participant' AND scope_key=NEW.sender_platform_user_id)
    OR EXISTS (SELECT 1 FROM participant_deletion_chat_scopes
               WHERE creator_account_id=NEW.creator_account_id AND chat_id=NEW.chat_id)
)
BEGIN
    SELECT RAISE(IGNORE);
END;
