-- An acknowledged stream may have lost newer rows under the former guards.
-- Request a fresh snapshot only for accounts with a broad deletion.
DELETE FROM ingest_checkpoints WHERE creator_account_id IN (
    SELECT creator_account_id FROM deletion_barriers WHERE scope_kind!='message'
);
DELETE FROM committed_snapshots WHERE creator_account_id IN (
    SELECT creator_account_id FROM deletion_barriers WHERE scope_kind!='message'
);
-- A first snapshot with all messages present can still commit safely. Preserve
-- its upstream removals even when an older guard scrubbed a chat record.
DELETE FROM snapshot_uploads AS u WHERE creator_account_id IN (
    SELECT creator_account_id FROM deletion_barriers WHERE scope_kind!='message'
) AND (state='committed' OR starting_checkpoint IS NOT NULL
    OR received_messages<>(SELECT count(*) FROM snapshot_message_records m
        WHERE m.creator_account_id=u.creator_account_id AND m.agent_installation_id=u.agent_installation_id
          AND m.agent_stream_id=u.agent_stream_id AND m.snapshot_id=u.snapshot_id
          AND (m.is_tombstone=1 OR NOT (EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=m.creator_account_id
        AND b.scope_kind='message' AND b.scope_key=m.message_id)
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=m.creator_account_id
        AND b.scope_kind='conversation' AND b.scope_key=m.chat_id AND sent_before_deletion(m.sent_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=m.creator_account_id
        AND b.scope_kind='account' AND b.scope_key='*' AND sent_before_deletion(m.sent_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=m.creator_account_id
        AND b.scope_kind='participant' AND b.scope_key=m.sender_platform_user_id AND sent_before_deletion(m.sent_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM participant_deletion_chat_scopes p
        WHERE p.creator_account_id=m.creator_account_id AND p.chat_id=m.chat_id AND sent_before_deletion(m.sent_at,p.deleted_at))))));

DROP TRIGGER deletion_barrier_guard_chat_insert;
CREATE TRIGGER deletion_barrier_guard_chat_insert
BEFORE INSERT ON account_chats
WHEN NEW.lifecycle_origin='ordinary' AND NOT EXISTS (SELECT 1 FROM account_chats c
    WHERE c.creator_account_id=NEW.creator_account_id AND c.chat_id=NEW.chat_id) AND (EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=NEW.creator_account_id
        AND b.scope_kind='conversation' AND b.scope_key=NEW.chat_id AND sent_before_deletion(NEW.upstream_updated_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=NEW.creator_account_id
        AND b.scope_kind='account' AND b.scope_key='*' AND sent_before_deletion(NEW.upstream_updated_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=NEW.creator_account_id
        AND b.scope_kind='participant' AND b.scope_key=NEW.platform_user_id AND sent_before_deletion(NEW.upstream_updated_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM participant_deletion_chat_scopes p
        WHERE p.creator_account_id=NEW.creator_account_id AND p.chat_id=NEW.chat_id AND sent_before_deletion(NEW.upstream_updated_at,p.deleted_at)))
BEGIN
    SELECT RAISE(IGNORE);
END;

DROP TRIGGER deletion_barrier_guard_message_insert;
CREATE TRIGGER deletion_barrier_guard_message_insert
BEFORE INSERT ON account_messages
WHEN NEW.lifecycle_origin='ordinary' AND (EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=NEW.creator_account_id
        AND b.scope_kind='message' AND b.scope_key=NEW.message_id)
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=NEW.creator_account_id
        AND b.scope_kind='conversation' AND b.scope_key=NEW.chat_id AND sent_before_deletion(NEW.sent_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=NEW.creator_account_id
        AND b.scope_kind='account' AND b.scope_key='*' AND sent_before_deletion(NEW.sent_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=NEW.creator_account_id
        AND b.scope_kind='participant' AND b.scope_key=NEW.sender_platform_user_id AND sent_before_deletion(NEW.sent_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM participant_deletion_chat_scopes p
        WHERE p.creator_account_id=NEW.creator_account_id AND p.chat_id=NEW.chat_id AND sent_before_deletion(NEW.sent_at,p.deleted_at)))
BEGIN
    SELECT RAISE(IGNORE);
END;

DROP TRIGGER deletion_barrier_guard_snapshot_chat_insert;
CREATE TRIGGER deletion_barrier_guard_snapshot_chat_insert
BEFORE INSERT ON snapshot_chat_records
WHEN NEW.is_tombstone IS NOT 1 AND NOT EXISTS (SELECT 1 FROM account_chats c
    WHERE c.creator_account_id=NEW.creator_account_id AND c.chat_id=NEW.chat_id) AND (EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=NEW.creator_account_id
        AND b.scope_kind='conversation' AND b.scope_key=NEW.chat_id AND sent_before_deletion(NEW.upstream_updated_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=NEW.creator_account_id
        AND b.scope_kind='account' AND b.scope_key='*' AND sent_before_deletion(NEW.upstream_updated_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=NEW.creator_account_id
        AND b.scope_kind='participant' AND b.scope_key=NEW.platform_user_id AND sent_before_deletion(NEW.upstream_updated_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM participant_deletion_chat_scopes p
        WHERE p.creator_account_id=NEW.creator_account_id AND p.chat_id=NEW.chat_id AND sent_before_deletion(NEW.upstream_updated_at,p.deleted_at)))
BEGIN
    SELECT RAISE(IGNORE);
END;

DROP TRIGGER deletion_barrier_guard_snapshot_message_insert;
CREATE TRIGGER deletion_barrier_guard_snapshot_message_insert
BEFORE INSERT ON snapshot_message_records
WHEN NEW.is_tombstone IS NOT 1 AND (EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=NEW.creator_account_id
        AND b.scope_kind='message' AND b.scope_key=NEW.message_id)
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=NEW.creator_account_id
        AND b.scope_kind='conversation' AND b.scope_key=NEW.chat_id AND sent_before_deletion(NEW.sent_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=NEW.creator_account_id
        AND b.scope_kind='account' AND b.scope_key='*' AND sent_before_deletion(NEW.sent_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=NEW.creator_account_id
        AND b.scope_kind='participant' AND b.scope_key=NEW.sender_platform_user_id AND sent_before_deletion(NEW.sent_at,b.deleted_at))
    OR EXISTS (SELECT 1 FROM participant_deletion_chat_scopes p
        WHERE p.creator_account_id=NEW.creator_account_id AND p.chat_id=NEW.chat_id AND sent_before_deletion(NEW.sent_at,p.deleted_at)))
BEGIN
    SELECT RAISE(IGNORE);
END;

DROP TRIGGER canonical_change_account_chats_update;
CREATE TRIGGER canonical_change_account_chats_update
AFTER UPDATE OF creator_account_id,chat_id,platform_user_id,display_name,upstream_updated_at,is_deleted,lifecycle_origin,lifecycle_started_at ON account_chats
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.chat_id IS NOT OLD.chat_id OR
     NEW.platform_user_id IS NOT OLD.platform_user_id OR
     NEW.display_name IS NOT OLD.display_name OR
     NEW.upstream_updated_at IS NOT OLD.upstream_updated_at OR
     NEW.lifecycle_origin IS NOT OLD.lifecycle_origin OR
     NEW.lifecycle_started_at IS NOT OLD.lifecycle_started_at OR
     NEW.is_deleted IS NOT OLD.is_deleted
BEGIN
    INSERT INTO canonical_change_requests VALUES (OLD.creator_account_id,'conversation',OLD.chat_id);
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,'conversation',NEW.chat_id
    WHERE NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.chat_id IS NOT OLD.chat_id;
END;

DROP TRIGGER canonical_change_account_messages_delete;
CREATE TRIGGER canonical_change_account_messages_delete
AFTER DELETE ON account_messages
BEGIN
    INSERT INTO canonical_change_record
    SELECT creator_account_id,'conversation',OLD.chat_id,0,0,canonical_revision,OLD.rowid,0
    FROM account_heads WHERE creator_account_id=OLD.creator_account_id
      AND NOT EXISTS (
          SELECT 1 FROM canonical_change_record WHERE creator_account_id=OLD.creator_account_id
              AND scope='conversation' AND scope_key=OLD.chat_id AND locator=OLD.rowid
              AND pending_from IS NOT NULL AND inserted=0)
      -- Only the deletion that removed this chat can stand in for its message removals.
      AND NOT (EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=OLD.creator_account_id
        AND b.scope_kind='conversation' AND b.scope_key=OLD.chat_id AND sent_before_deletion(CASE WHEN OLD.lifecycle_origin='creator_import' THEN OLD.lifecycle_started_at ELSE OLD.sent_at END,b.deleted_at))
    OR EXISTS (SELECT 1 FROM participant_deletion_chat_scopes p
        WHERE p.creator_account_id=OLD.creator_account_id AND p.chat_id=OLD.chat_id AND sent_before_deletion(CASE WHEN OLD.lifecycle_origin='creator_import' THEN OLD.lifecycle_started_at ELSE OLD.sent_at END,p.deleted_at)))
    ON CONFLICT DO UPDATE SET pending_from=coalesce(pending_from,excluded.pending_from),inserted=0
    WHERE pending_from IS NULL OR inserted=1;
    INSERT INTO canonical_change_requests
    SELECT OLD.creator_account_id,CASE WHEN chat_id IS NULL THEN 'account' ELSE 'conversation' END,coalesce(chat_id,'')
    FROM entity_tombstones
    WHERE creator_account_id=OLD.creator_account_id AND entity_kind='message' AND entity_id=OLD.message_id
      AND chat_id IS NOT OLD.chat_id
    UNION ALL
    SELECT OLD.creator_account_id,'account',''
    WHERE NOT EXISTS (SELECT 1 FROM canonical_change_record WHERE creator_account_id=OLD.creator_account_id
                       AND scope='account' AND scope_key='' AND locator='' AND pending_from IS NOT NULL)
      AND EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=OLD.creator_account_id
                  AND scope_kind='message' AND scope_key=OLD.message_id)
      AND NOT EXISTS (SELECT 1 FROM entity_tombstones WHERE creator_account_id=OLD.creator_account_id
                      AND entity_kind='message' AND entity_id=OLD.message_id);
END;

DROP TRIGGER deletion_barrier_redact_raw_ingest_insert;

CREATE TRIGGER deletion_barrier_redact_raw_ingest_insert
AFTER INSERT ON raw_ingest_events
BEGIN
    INSERT INTO raw_event_references
    SELECT DISTINCT * FROM raw_event_scopes
    WHERE creator_account_id=NEW.creator_account_id AND agent_installation_id=NEW.agent_installation_id
      AND agent_stream_id=NEW.agent_stream_id AND event_id=NEW.event_id;

    UPDATE raw_ingest_events SET event_json='{"redacted_by_deletion_barrier":true}'
    WHERE creator_account_id=NEW.creator_account_id AND agent_installation_id=NEW.agent_installation_id
      AND agent_stream_id=NEW.agent_stream_id AND event_id=NEW.event_id
      AND NEW.event_json<>'{"redacted_by_deletion_barrier":true}'
      AND (
          EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=NEW.creator_account_id
                  AND scope_kind='account' AND scope_key='*' AND sent_before_deletion(CASE json_extract(NEW.event_json,'$.change.type')
                      WHEN 'message.upsert' THEN json_extract(NEW.event_json,'$.change.message.sent_at')
                      WHEN 'chat.upsert' THEN json_extract(NEW.event_json,'$.change.chat.updated_at') END,deleted_at))
          OR EXISTS (
              SELECT 1 FROM raw_event_references AS r
              WHERE r.creator_account_id=NEW.creator_account_id AND r.agent_installation_id=NEW.agent_installation_id
                AND r.agent_stream_id=NEW.agent_stream_id AND r.event_id=NEW.event_id
                AND (
                    EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=r.creator_account_id
                            AND scope_kind=r.scope_kind AND scope_key=r.scope_key
                            AND (scope_kind='message' OR sent_before_deletion(CASE json_extract(NEW.event_json,'$.change.type')
                      WHEN 'message.upsert' THEN json_extract(NEW.event_json,'$.change.message.sent_at')
                      WHEN 'chat.upsert' THEN json_extract(NEW.event_json,'$.change.chat.updated_at') END,deleted_at)))
                    OR (r.scope_kind='conversation' AND EXISTS (
                        SELECT 1 FROM participant_deletion_chat_scopes
                        WHERE creator_account_id=r.creator_account_id AND chat_id=r.scope_key AND sent_before_deletion(CASE json_extract(NEW.event_json,'$.change.type')
                      WHEN 'message.upsert' THEN json_extract(NEW.event_json,'$.change.message.sent_at')
                      WHEN 'chat.upsert' THEN json_extract(NEW.event_json,'$.change.chat.updated_at') END,deleted_at)
                    ))
                )
          )
      );
END;

DROP TRIGGER deletion_barrier_redact_raw_ingest_update;
CREATE TRIGGER deletion_barrier_redact_raw_ingest_update
AFTER UPDATE OF event_json ON raw_ingest_events
BEGIN
    DELETE FROM raw_event_references
    WHERE creator_account_id=NEW.creator_account_id AND agent_installation_id=NEW.agent_installation_id
      AND agent_stream_id=NEW.agent_stream_id AND event_id=NEW.event_id;

    INSERT INTO raw_event_references
    SELECT DISTINCT * FROM raw_event_scopes
    WHERE creator_account_id=NEW.creator_account_id AND agent_installation_id=NEW.agent_installation_id
      AND agent_stream_id=NEW.agent_stream_id AND event_id=NEW.event_id;

    UPDATE raw_ingest_events SET event_json='{"redacted_by_deletion_barrier":true}'
    WHERE creator_account_id=NEW.creator_account_id AND agent_installation_id=NEW.agent_installation_id
      AND agent_stream_id=NEW.agent_stream_id AND event_id=NEW.event_id
      AND NEW.event_json<>'{"redacted_by_deletion_barrier":true}'
      AND (
          EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=NEW.creator_account_id
                  AND scope_kind='account' AND scope_key='*' AND sent_before_deletion(CASE json_extract(NEW.event_json,'$.change.type')
                      WHEN 'message.upsert' THEN json_extract(NEW.event_json,'$.change.message.sent_at')
                      WHEN 'chat.upsert' THEN json_extract(NEW.event_json,'$.change.chat.updated_at') END,deleted_at))
          OR EXISTS (
              SELECT 1 FROM raw_event_references AS r
              WHERE r.creator_account_id=NEW.creator_account_id AND r.agent_installation_id=NEW.agent_installation_id
                AND r.agent_stream_id=NEW.agent_stream_id AND r.event_id=NEW.event_id
                AND (
                    EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=r.creator_account_id
                            AND scope_kind=r.scope_kind AND scope_key=r.scope_key
                            AND (scope_kind='message' OR sent_before_deletion(CASE json_extract(NEW.event_json,'$.change.type')
                      WHEN 'message.upsert' THEN json_extract(NEW.event_json,'$.change.message.sent_at')
                      WHEN 'chat.upsert' THEN json_extract(NEW.event_json,'$.change.chat.updated_at') END,deleted_at)))
                    OR (r.scope_kind='conversation' AND EXISTS (
                        SELECT 1 FROM participant_deletion_chat_scopes
                        WHERE creator_account_id=r.creator_account_id AND chat_id=r.scope_key AND sent_before_deletion(CASE json_extract(NEW.event_json,'$.change.type')
                      WHEN 'message.upsert' THEN json_extract(NEW.event_json,'$.change.message.sent_at')
                      WHEN 'chat.upsert' THEN json_extract(NEW.event_json,'$.change.chat.updated_at') END,deleted_at)
                    ))
                )
          )
      );
END;
