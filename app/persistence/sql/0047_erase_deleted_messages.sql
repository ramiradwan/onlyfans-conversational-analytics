-- A retry only needs the original fingerprint. Preserve the same deletion
-- scope as a new receipt, including the message's original send time.
UPDATE raw_ingest_events
SET event_json=json_object('body_discarded',json('true'),'change',json_object(
    'type','message.upsert','message',json_object(
        'message_id',json_extract(event_json,'$.change.message.message_id'),
        'chat_id',json_extract(event_json,'$.change.message.chat_id'),
        'sender_platform_user_id',json_extract(event_json,'$.change.message.sender_platform_user_id'),
        'sent_at',json_extract(event_json,'$.change.message.sent_at'))))
WHERE json_extract(event_json,'$.change.type')='message.upsert'
  AND json_type(event_json,'$.change.message.text') IS NOT NULL;

-- Only omit the covered rows from a concurrent upload. Other messages and
-- the deletion markers themselves still belong to its validated receipt.
CREATE TRIGGER omit_staged_deleted_messages AFTER INSERT ON entity_tombstones
BEGIN
    INSERT INTO snapshot_message_omissions
    SELECT * FROM snapshot_message_omissions WHERE locator IN (
        SELECT rowid FROM snapshot_message_records
        WHERE NEW.entity_kind='message' AND creator_account_id=NEW.creator_account_id
          AND message_id=NEW.entity_id AND is_tombstone=0
        UNION ALL
        SELECT rowid FROM snapshot_message_records
        WHERE NEW.entity_kind='chat' AND creator_account_id=NEW.creator_account_id
          AND chat_id=NEW.entity_id AND is_tombstone=0
    );
END;

CREATE TRIGGER omit_redelivered_messages BEFORE INSERT ON snapshot_message_records
WHEN NEW.is_tombstone=0 AND (
    EXISTS (SELECT 1 FROM entity_tombstones WHERE creator_account_id=NEW.creator_account_id
            AND entity_kind='message' AND entity_id=NEW.message_id)
 OR EXISTS (SELECT 1 FROM entity_tombstones WHERE creator_account_id=NEW.creator_account_id
            AND entity_kind='chat' AND entity_id=NEW.chat_id)
)
BEGIN
    UPDATE snapshot_uploads SET omitted_messages=omitted_messages+1
     WHERE creator_account_id=NEW.creator_account_id AND agent_installation_id=NEW.agent_installation_id
       AND agent_stream_id=NEW.agent_stream_id AND snapshot_id=NEW.snapshot_id AND state='staging';
    SELECT RAISE(IGNORE);
END;

INSERT INTO snapshot_message_omissions
SELECT * FROM snapshot_message_omissions WHERE locator IN (
    SELECT rowid FROM snapshot_message_records m WHERE is_tombstone=0 AND (
        EXISTS (SELECT 1 FROM entity_tombstones WHERE creator_account_id=m.creator_account_id
                AND entity_kind='message' AND entity_id=m.message_id)
     OR EXISTS (SELECT 1 FROM entity_tombstones WHERE creator_account_id=m.creator_account_id
                AND entity_kind='chat' AND entity_id=m.chat_id)
    )
);

-- The hidden row used to prevent the same ID being delivered to another
-- chat. Keep its identity when removing the row and its staged copies.
INSERT INTO entity_tombstones(
    creator_account_id,entity_kind,entity_id,chat_id,stream_epoch,source_seq,event_id,deleted_at
)
SELECT t.creator_account_id,'message',m.message_id,t.entity_id,t.stream_epoch,t.source_seq,t.event_id,t.deleted_at
FROM entity_tombstones t JOIN account_messages m
  ON m.creator_account_id=t.creator_account_id AND m.chat_id=t.entity_id
WHERE t.entity_kind='chat' AND (m.is_deleted=1 OR m.lifecycle_origin='ordinary'
    OR sent_before_deletion(m.sent_at,t.deleted_at) OR sent_before_deletion(m.lifecycle_started_at,t.deleted_at))
  AND NOT EXISTS (SELECT 1 FROM entity_tombstones WHERE creator_account_id=t.creator_account_id
                  AND entity_kind='message' AND entity_id=m.message_id);

-- A deliberate import could previously reuse an erased ID or bypass an
-- earlier cutoff by changing the arrival time.
CREATE TEMP TABLE erased_messages AS
SELECT m.creator_account_id,m.message_id FROM account_messages m
WHERE EXISTS (SELECT 1 FROM entity_tombstones WHERE creator_account_id=m.creator_account_id
            AND entity_kind='message' AND entity_id=m.message_id)
 OR (m.lifecycle_origin='creator_import' AND (EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=m.creator_account_id
        AND b.scope_kind='message' AND b.scope_key=m.message_id)
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=m.creator_account_id
        AND b.scope_kind='conversation' AND b.scope_key=m.chat_id AND (sent_before_deletion(m.sent_at,b.deleted_at) OR (m.lifecycle_origin='creator_import' AND sent_before_deletion(m.lifecycle_started_at,b.deleted_at))))
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=m.creator_account_id
        AND b.scope_kind='account' AND b.scope_key='*' AND (sent_before_deletion(m.sent_at,b.deleted_at) OR (m.lifecycle_origin='creator_import' AND sent_before_deletion(m.lifecycle_started_at,b.deleted_at))))
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=m.creator_account_id
        AND b.scope_kind='participant' AND b.scope_key=m.sender_platform_user_id AND (sent_before_deletion(m.sent_at,b.deleted_at) OR (m.lifecycle_origin='creator_import' AND sent_before_deletion(m.lifecycle_started_at,b.deleted_at))))
    OR EXISTS (SELECT 1 FROM participant_deletion_chat_scopes p
        WHERE p.creator_account_id=m.creator_account_id AND p.chat_id=m.chat_id AND (sent_before_deletion(m.sent_at,p.deleted_at) OR (m.lifecycle_origin='creator_import' AND sent_before_deletion(m.lifecycle_started_at,p.deleted_at)))))
);

DELETE FROM entity_conflicts WHERE entity_kind='message' AND (creator_account_id,entity_id) IN (
    SELECT creator_account_id,message_id FROM erased_messages
);
DELETE FROM account_messages WHERE (creator_account_id,message_id) IN (
    SELECT creator_account_id,message_id FROM erased_messages
);
UPDATE account_heads SET canonical_revision=canonical_revision+1,updated_at=:applied_at
WHERE creator_account_id IN (SELECT creator_account_id FROM erased_messages);
INSERT INTO projection_work(creator_account_id,canonical_revision,work_kind,created_at,erase)
SELECT creator_account_id,canonical_revision,'reseed',:applied_at,1 FROM account_heads
WHERE creator_account_id IN (SELECT creator_account_id FROM erased_messages);
DROP TABLE erased_messages;

-- Seek the sender's removed messages by the earlier of sending and import.
DROP INDEX canonical_change_fan_messages;
CREATE INDEX canonical_change_fan_messages
    ON account_messages(creator_account_id, sender_platform_user_id,
        CASE WHEN lifecycle_origin='creator_import'
         THEN min(retention_utc_us_or_null(sent_at),retention_utc_us_or_null(lifecycle_started_at))
         ELSE retention_utc_us_or_null(sent_at) END, chat_id);
