-- Replace the former lifetime checks before reconciling historical cutoffs.
-- Pending sources also locate unfinished members of a partially sealed job.
DROP TRIGGER knowledge_barrier_insert;
DROP TRIGGER knowledge_barrier_update;
DROP TRIGGER knowledge_participant_scope;
DROP TRIGGER knowledge_result_barrier_insert;
DROP TRIGGER knowledge_result_barrier_update;
DROP TRIGGER knowledge_result_barrier_wide_insert;
DROP TRIGGER knowledge_result_barrier_wide_update;
DROP TRIGGER knowledge_result_participant;
DROP VIEW knowledge_barrier_jobs;
DROP VIEW knowledge_result_barriers;

-- A missing, deleted or mismatched source cannot prove a later lifetime.
CREATE VIEW knowledge_barrier_jobs AS
SELECT r.*, CASE WHEN m.lifecycle_origin='creator_import' THEN m.lifecycle_started_at
                 ELSE m.sent_at END AS source_at,
            CASE WHEN m.lifecycle_origin='creator_import' THEN m.lifecycle_started_at END AS imported_at
FROM (
    SELECT job_id,creator_account_id,conversation_id,message_id,participant_id FROM knowledge_sources
    UNION ALL
    SELECT job_id,creator_account_id,conversation_id,message_id,participant_id FROM knowledge_results
) r LEFT JOIN account_messages m ON m.creator_account_id=r.creator_account_id AND m.message_id=r.message_id
    AND m.chat_id=r.conversation_id AND m.sender_platform_user_id=r.participant_id AND m.is_deleted=0;

-- One covered member retires its entire seal or unsealed job. Retire a seal
-- first so its own cascade can release any remaining staging rows.
CREATE TRIGGER knowledge_barrier_retire INSTEAD OF INSERT ON knowledge_barrier_jobs
BEGIN
    INSERT INTO knowledge_retiring SELECT job_id FROM knowledge_seals WHERE job_id=NEW.job_id;
    DELETE FROM knowledge_jobs WHERE job_id=NEW.job_id;
END;

-- Give the frequent single-message expiry its own indexed lookup. Ordinary
-- messages have no import time and remain covered regardless of sent_at.
CREATE TRIGGER knowledge_barrier_insert AFTER INSERT ON deletion_barriers WHEN NEW.scope_kind='message'
BEGIN
    INSERT INTO knowledge_barrier_jobs(job_id)
    SELECT DISTINCT job_id FROM knowledge_barrier_jobs
    WHERE creator_account_id=NEW.creator_account_id AND message_id=NEW.scope_key
      AND sent_before_deletion(imported_at,NEW.deleted_at);
END;
CREATE TRIGGER knowledge_barrier_update
AFTER UPDATE OF creator_account_id,scope_kind,scope_key,deleted_at ON deletion_barriers WHEN NEW.scope_kind='message'
BEGIN
    INSERT INTO knowledge_barrier_jobs(job_id)
    SELECT DISTINCT job_id FROM knowledge_barrier_jobs
    WHERE creator_account_id=NEW.creator_account_id AND message_id=NEW.scope_key
      AND sent_before_deletion(imported_at,NEW.deleted_at);
END;

CREATE VIEW knowledge_barrier_scopes AS
    SELECT job_id,creator_account_id,'account' AS kind,'*' AS key,source_at FROM knowledge_barrier_jobs
    UNION ALL SELECT job_id,creator_account_id,'conversation',conversation_id,source_at FROM knowledge_barrier_jobs
    UNION ALL SELECT job_id,creator_account_id,'participant',participant_id,source_at FROM knowledge_barrier_jobs;

CREATE TRIGGER knowledge_barrier_wide_insert AFTER INSERT ON deletion_barriers WHEN NEW.scope_kind!='message'
BEGIN
    INSERT INTO knowledge_barrier_jobs(job_id)
    SELECT DISTINCT job_id FROM knowledge_barrier_scopes
    WHERE creator_account_id=NEW.creator_account_id AND kind=NEW.scope_kind AND key=NEW.scope_key
      AND sent_before_deletion(source_at,NEW.deleted_at);
END;
CREATE TRIGGER knowledge_barrier_wide_update
AFTER UPDATE OF creator_account_id,scope_kind,scope_key,deleted_at ON deletion_barriers WHEN NEW.scope_kind!='message'
BEGIN
    INSERT INTO knowledge_barrier_jobs(job_id)
    SELECT DISTINCT job_id FROM knowledge_barrier_scopes
    WHERE creator_account_id=NEW.creator_account_id AND kind=NEW.scope_kind AND key=NEW.scope_key
      AND sent_before_deletion(source_at,NEW.deleted_at);
END;

CREATE TRIGGER knowledge_participant_scope_insert AFTER INSERT ON participant_deletion_chat_scopes
BEGIN
    INSERT INTO knowledge_barrier_jobs(job_id)
    SELECT DISTINCT job_id FROM knowledge_barrier_jobs
    WHERE creator_account_id=NEW.creator_account_id AND conversation_id=NEW.chat_id
      AND sent_before_deletion(source_at,NEW.deleted_at);
END;
CREATE TRIGGER knowledge_participant_scope
AFTER UPDATE OF creator_account_id,chat_id,deleted_at ON participant_deletion_chat_scopes
BEGIN
    INSERT INTO knowledge_barrier_jobs(job_id)
    SELECT DISTINCT job_id FROM knowledge_barrier_jobs
    WHERE creator_account_id=NEW.creator_account_id AND conversation_id=NEW.chat_id
      AND sent_before_deletion(source_at,NEW.deleted_at);
END;

-- Before v41 a second account deletion could overwrite a later cutoff.
-- Reconcile retained requests without replaying the managed operation or
-- discarding independent staged work. The old account guard already blocked
-- all ordinary delivery. Check each staging receipt below against the new cut.
DROP TRIGGER managed_account_deletion_operation_update;
DROP TRIGGER deletion_barrier_scrub_update;
UPDATE deletion_barriers AS b
SET deleted_at=(
    SELECT requested_at FROM managed_deletion_operations
    WHERE creator_account_id=b.creator_account_id
    ORDER BY retention_utc_us(requested_at) DESC LIMIT 1
)
WHERE scope_kind='account' AND scope_key='*' AND EXISTS (
    SELECT 1 FROM managed_deletion_operations
    WHERE creator_account_id=b.creator_account_id
      AND retention_utc_us(requested_at)>retention_utc_us(b.deleted_at)
);

CREATE TRIGGER managed_account_deletion_operation_update
AFTER UPDATE OF deletion_revision, deleted_at, provenance ON deletion_barriers
WHEN NEW.scope_kind = 'account'
 AND (NEW.provenance GLOB 'creator_delete:*' OR NEW.provenance GLOB 'unlink_delete:*')
BEGIN
    INSERT OR IGNORE INTO managed_deletion_operations (
        operation_id, creator_account_id, deletion_revision, status,
        requested_at, updated_at
    ) VALUES (
        substr(NEW.provenance, instr(NEW.provenance, ':') + 1),
        NEW.creator_account_id,
        NEW.deletion_revision,
        'pending',
        NEW.deleted_at,
        NEW.deleted_at
    );
END;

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

-- Account separately for intentionally covered records. A receipt must
-- never stand in for a live staged message that unexpectedly disappeared.
ALTER TABLE snapshot_uploads ADD COLUMN omitted_messages INTEGER NOT NULL DEFAULT 0 CHECK (omitted_messages>=0);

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
    UPDATE snapshot_uploads SET omitted_messages=omitted_messages+1
     WHERE creator_account_id=NEW.creator_account_id AND agent_installation_id=NEW.agent_installation_id
       AND agent_stream_id=NEW.agent_stream_id AND snapshot_id=NEW.snapshot_id AND state='staging';
    SELECT RAISE(IGNORE);
END;

-- Only the intentional participant scrub goes through this view. A plain
-- DELETE cannot count toward the upload's receipt.
CREATE VIEW snapshot_message_omissions AS
SELECT rowid AS locator,creator_account_id,agent_installation_id,agent_stream_id,snapshot_id
FROM snapshot_message_records;

CREATE TRIGGER snapshot_message_omit INSTEAD OF INSERT ON snapshot_message_omissions
BEGIN
    UPDATE snapshot_uploads SET omitted_messages=omitted_messages+1
     WHERE creator_account_id=NEW.creator_account_id AND agent_installation_id=NEW.agent_installation_id
       AND agent_stream_id=NEW.agent_stream_id AND snapshot_id=NEW.snapshot_id AND state='staging';
    DELETE FROM snapshot_message_records WHERE rowid=NEW.locator;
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

-- A named chat has an owner. In an unnamed chat infer one only when
-- all incoming messages identify the same person. A saved mapping survives
-- a deletion and identifies a later chat with only outgoing messages.
-- A different explicit owner stops a prior mapping from advancing.
CREATE VIEW participant_deletion_candidates(creator_account_id,participant_scope_key,chat_id) AS
SELECT creator_account_id,platform_user_id,chat_id FROM account_chats
UNION ALL
-- Capture an explicit staged identity before its profile is scrubbed. Never
-- override canonical ownership or choose between conflicting uploads.
SELECT s.creator_account_id,s.platform_user_id,s.chat_id
  FROM snapshot_chat_records s INDEXED BY snapshot_chat_participant
 WHERE s.is_tombstone=0 AND s.record_kind='full'
   AND NOT EXISTS (SELECT 1 FROM account_chats c
       WHERE c.creator_account_id=s.creator_account_id AND c.chat_id=s.chat_id)
   AND NOT EXISTS (SELECT 1 FROM snapshot_chat_records other INDEXED BY snapshot_chat_identity
       WHERE other.creator_account_id=s.creator_account_id AND other.chat_id=s.chat_id
         AND other.platform_user_id<>s.platform_user_id)
UNION ALL
SELECT m.creator_account_id,m.sender_platform_user_id,m.chat_id
  FROM (SELECT DISTINCT creator_account_id,sender_platform_user_id,chat_id
        FROM account_messages INDEXED BY canonical_change_fan_messages WHERE direction='inbound') m
 CROSS JOIN account_chats c USING(creator_account_id,chat_id)
 WHERE c.platform_user_id IS NULL
   AND NOT EXISTS (SELECT 1 FROM account_messages other
       WHERE other.creator_account_id=m.creator_account_id AND other.chat_id=m.chat_id
         AND other.direction='inbound' AND other.sender_platform_user_id<>m.sender_platform_user_id)
UNION ALL
SELECT p.creator_account_id,p.participant_scope_key,p.chat_id FROM participant_deletion_chat_scopes p
 WHERE NOT EXISTS (SELECT 1 FROM account_chats c WHERE c.creator_account_id=p.creator_account_id
       AND c.chat_id=p.chat_id AND c.platform_user_id<>p.participant_scope_key)
   AND NOT EXISTS (SELECT 1 FROM account_messages m WHERE m.creator_account_id=p.creator_account_id
       AND m.chat_id=p.chat_id AND m.direction='inbound' AND m.sender_platform_user_id<>p.participant_scope_key);

-- Replacement must run the same scrub as a first mapping. An outer barrier
-- upsert overrides INSERT OR REPLACE in its trigger, so replace explicitly.
CREATE VIEW participant_deletion_refresh AS SELECT * FROM participant_deletion_chat_scopes;
CREATE TRIGGER participant_deletion_refresh_scope INSTEAD OF INSERT ON participant_deletion_refresh
WHEN NOT EXISTS (SELECT 1 FROM participant_deletion_chat_scopes p
    WHERE p.creator_account_id=NEW.creator_account_id AND p.participant_scope_key=NEW.participant_scope_key
      AND p.chat_id=NEW.chat_id AND (
        retention_utc_us(p.deleted_at)>retention_utc_us(NEW.deleted_at)
        OR (retention_utc_us(p.deleted_at)=retention_utc_us(NEW.deleted_at)
            AND (p.deletion_revision>=NEW.deletion_revision OR NOT EXISTS (
                SELECT 1 FROM account_chats WHERE creator_account_id=p.creator_account_id AND chat_id=p.chat_id)))))
BEGIN
    DELETE FROM participant_deletion_chat_scopes
     WHERE creator_account_id=NEW.creator_account_id AND participant_scope_key=NEW.participant_scope_key AND chat_id=NEW.chat_id;
    INSERT INTO participant_deletion_chat_scopes VALUES (
        NEW.creator_account_id,NEW.participant_scope_key,NEW.chat_id,NEW.deletion_revision,NEW.deleted_at);
END;

-- Resolve new mappings before pruning a staged profile in the same trigger.
-- Only live deletion can advance an existing mapping: a backup can have
-- out-of-date information about ownership.
DROP TRIGGER deletion_barrier_capture_participant_chats_insert;
DROP TRIGGER deletion_barrier_capture_participant_chats_update;

-- A restore can introduce an older mark into a newer backup. Resolve raw
-- events by their own clock and keep single-message erasure unconditional.
-- A mapped chat has the same raw references and uploads as a conversation.
CREATE VIEW deletion_scope_scrub AS
SELECT creator_account_id,scope_kind,scope_key,deleted_at FROM deletion_barriers;

CREATE TRIGGER deletion_scope_scrub_records INSTEAD OF INSERT ON deletion_scope_scrub
BEGIN
    DELETE FROM raw_ingest_events WHERE rowid IN (
        SELECT e.rowid FROM raw_event_references AS r CROSS JOIN raw_ingest_events AS e
        USING(creator_account_id,agent_installation_id,agent_stream_id,event_id)
        WHERE r.creator_account_id=NEW.creator_account_id AND r.scope_key=NEW.scope_key
          AND r.scope_kind=CASE WHEN NEW.scope_kind='staged_chat' THEN 'conversation' ELSE NEW.scope_kind END
          AND (NEW.scope_kind='message' OR sent_before_deletion(CASE json_extract(e.event_json,'$.change.type')
            WHEN 'message.upsert' THEN json_extract(e.event_json,'$.change.message.sent_at')
            WHEN 'chat.upsert' THEN json_extract(e.event_json,'$.change.chat.updated_at') END,NEW.deleted_at))
    );
    DELETE FROM committed_snapshots WHERE (creator_account_id,agent_installation_id,agent_stream_id,snapshot_id) IN (
        SELECT creator_account_id,agent_installation_id,agent_stream_id,snapshot_id
        FROM retention_snapshot_scopes AS s
        WHERE s.creator_account_id=NEW.creator_account_id AND s.scope_kind=NEW.scope_kind AND s.scope_key=NEW.scope_key
    );
    DELETE FROM snapshot_uploads WHERE (creator_account_id,agent_installation_id,agent_stream_id,snapshot_id) IN (
        SELECT creator_account_id,agent_installation_id,agent_stream_id,snapshot_id
        FROM retention_snapshot_scopes AS s
        WHERE s.creator_account_id=NEW.creator_account_id AND s.scope_kind=NEW.scope_kind AND s.scope_key=NEW.scope_key
    );

    INSERT INTO snapshot_message_omissions
    SELECT * FROM snapshot_message_omissions
    WHERE NEW.scope_kind IN ('participant','staged_chat') AND locator IN (
        SELECT rowid FROM snapshot_message_records INDEXED BY snapshot_message_chat
        WHERE NEW.scope_kind='staged_chat' AND creator_account_id=NEW.creator_account_id
          AND chat_id=NEW.scope_key AND is_tombstone=0 AND sent_before_deletion(sent_at,NEW.deleted_at)
        UNION ALL
        SELECT rowid FROM snapshot_message_records INDEXED BY snapshot_message_sender
        WHERE NEW.scope_kind='participant' AND creator_account_id=NEW.creator_account_id
          AND sender_platform_user_id=NEW.scope_key AND is_tombstone=0 AND sent_before_deletion(sent_at,NEW.deleted_at)
        UNION ALL
        SELECT m.rowid FROM snapshot_chat_records AS c INDEXED BY snapshot_chat_participant
        CROSS JOIN snapshot_message_records AS m INDEXED BY snapshot_messages_by_chat
        USING(creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,chat_id)
        WHERE NEW.scope_kind='participant' AND c.creator_account_id=NEW.creator_account_id AND c.platform_user_id=NEW.scope_key
          AND m.is_tombstone=0 AND sent_before_deletion(m.sent_at,NEW.deleted_at)
    );
    DELETE FROM snapshot_chat_records
    WHERE NEW.scope_kind='staged_chat' AND creator_account_id=NEW.creator_account_id AND chat_id=NEW.scope_key
      AND is_tombstone=0 AND sent_before_deletion(upstream_updated_at,NEW.deleted_at);
    DELETE FROM snapshot_chat_records
    WHERE NEW.scope_kind='participant' AND creator_account_id=NEW.creator_account_id AND platform_user_id=NEW.scope_key
      AND sent_before_deletion(upstream_updated_at,NEW.deleted_at);
    DELETE FROM raw_ingest_events WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id
      AND sent_before_deletion(CASE json_extract(event_json,'$.change.type')
            WHEN 'message.upsert' THEN json_extract(event_json,'$.change.message.sent_at')
            WHEN 'chat.upsert' THEN json_extract(event_json,'$.change.chat.updated_at') END,NEW.deleted_at);
    DELETE FROM committed_snapshots WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
    DELETE FROM snapshot_uploads WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
END;

DROP TRIGGER deletion_barrier_scrub_insert;
CREATE TRIGGER deletion_barrier_scrub_insert
AFTER INSERT ON deletion_barriers
BEGIN
    INSERT INTO participant_deletion_refresh
    SELECT DISTINCT NEW.creator_account_id,NEW.scope_key,chat_id,NEW.deletion_revision,NEW.deleted_at
      FROM participant_deletion_candidates c
     WHERE NEW.scope_kind='participant' AND c.creator_account_id=NEW.creator_account_id
       AND c.participant_scope_key=NEW.scope_key
       AND NOT EXISTS (SELECT 1 FROM participant_deletion_chat_scopes p
           WHERE p.creator_account_id=c.creator_account_id AND p.participant_scope_key=c.participant_scope_key
             AND p.chat_id=c.chat_id);
    INSERT INTO deletion_scope_scrub VALUES (NEW.creator_account_id,NEW.scope_kind,NEW.scope_key,NEW.deleted_at);
END;

CREATE TRIGGER deletion_barrier_scrub_update
AFTER UPDATE OF creator_account_id,scope_kind,scope_key,deletion_revision,deleted_at ON deletion_barriers
BEGIN
    INSERT INTO participant_deletion_refresh
    SELECT DISTINCT NEW.creator_account_id,NEW.scope_key,chat_id,NEW.deletion_revision,NEW.deleted_at
      FROM participant_deletion_candidates c
     WHERE NEW.scope_kind='participant' AND c.creator_account_id=NEW.creator_account_id
       AND c.participant_scope_key=NEW.scope_key
       AND NOT EXISTS (SELECT 1 FROM participant_deletion_chat_scopes p
           WHERE p.creator_account_id=c.creator_account_id AND p.participant_scope_key=c.participant_scope_key
             AND p.chat_id=c.chat_id);
    INSERT INTO deletion_scope_scrub VALUES (NEW.creator_account_id,NEW.scope_kind,NEW.scope_key,NEW.deleted_at);
END;

-- A restored mapping can be older than messages in the target chat.
DROP TRIGGER participant_deletion_chat_scope_scrub;
CREATE TRIGGER participant_deletion_chat_scope_scrub
AFTER INSERT ON participant_deletion_chat_scopes
BEGIN
    -- Without a canonical parent there are no canonical message identities
    -- to invalidate. Keep newer staging and unrelated work in the upload.
    INSERT INTO deletion_scope_scrub
    SELECT NEW.creator_account_id,CASE WHEN EXISTS (SELECT 1 FROM account_chats
        WHERE creator_account_id=NEW.creator_account_id AND chat_id=NEW.chat_id)
        THEN 'conversation' ELSE 'staged_chat' END,NEW.chat_id,NEW.deleted_at;
    DELETE FROM account_messages
     WHERE creator_account_id=NEW.creator_account_id AND chat_id=NEW.chat_id
       AND sent_before_deletion(CASE WHEN lifecycle_origin='creator_import' THEN lifecycle_started_at
                                    ELSE sent_at END,NEW.deleted_at);

    DELETE FROM account_chats
     WHERE creator_account_id=NEW.creator_account_id AND chat_id=NEW.chat_id
       AND NOT EXISTS (SELECT 1 FROM account_messages
                        WHERE creator_account_id=NEW.creator_account_id AND chat_id=NEW.chat_id);
END;
