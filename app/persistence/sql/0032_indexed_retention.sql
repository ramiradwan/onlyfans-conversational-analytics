-- Normalize offsets without losing fractional seconds. Include upstream tombstones.
INSERT INTO archive_membership(
    creator_account_id,message_id,source_event_at,working_purpose,vault_purpose,updated_at
)
SELECT m.creator_account_id,m.message_id,m.sent_at,1,0,m.updated_at
FROM account_messages AS m
WHERE NOT EXISTS (
    SELECT 1 FROM archive_membership AS a
    WHERE a.creator_account_id=m.creator_account_id AND a.message_id=m.message_id
);

CREATE INDEX archive_membership_due ON archive_membership(
    creator_account_id,working_purpose,vault_purpose,retention_utc_us(source_event_at),message_id
);

DROP TRIGGER archive_membership_on_message_insert;
CREATE TRIGGER archive_membership_on_message_insert
AFTER INSERT ON account_messages
BEGIN
    INSERT INTO archive_membership(
        creator_account_id, message_id, source_event_at,
        working_purpose, vault_purpose, vault_policy_revision, updated_at
    )
    VALUES (
        NEW.creator_account_id,
        NEW.message_id,
        NEW.sent_at,
        1,
        COALESCE((
            SELECT CASE
                WHEN vault_enabled=1 AND (
                    policy_type<>'indefinite_until_delete' OR indefinite_gate_state='open'
                ) THEN 1 ELSE 0 END
            FROM archive_policies WHERE creator_account_id=NEW.creator_account_id
        ), 0),
        (SELECT policy_revision FROM archive_policies
         WHERE creator_account_id=NEW.creator_account_id),
        NEW.updated_at
    )
    ON CONFLICT(creator_account_id, message_id) DO UPDATE SET
        source_event_at=excluded.source_event_at,
        working_purpose=1,
        vault_purpose=excluded.vault_purpose,
        vault_policy_revision=excluded.vault_policy_revision,
        updated_at=excluded.updated_at;
END;

CREATE INDEX raw_ingest_age ON raw_ingest_events(creator_account_id,committed_at);
CREATE INDEX snapshot_upload_age ON snapshot_uploads(creator_account_id,created_at);
CREATE INDEX snapshot_commit_age ON committed_snapshots(creator_account_id,committed_at);
CREATE INDEX snapshot_message_identity ON snapshot_message_records(creator_account_id,message_id);
CREATE INDEX snapshot_message_chat ON snapshot_message_records(creator_account_id,chat_id);
CREATE INDEX snapshot_message_sender ON snapshot_message_records(creator_account_id,sender_platform_user_id);
CREATE INDEX snapshot_chat_identity ON snapshot_chat_records(creator_account_id,chat_id);
CREATE INDEX snapshot_chat_participant ON snapshot_chat_records(creator_account_id,platform_user_id);
CREATE INDEX snapshot_message_chunk ON snapshot_message_records(
    creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,chunk_index
);
CREATE INDEX snapshot_chat_chunk ON snapshot_chat_records(
    creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,chunk_index
);
CREATE INDEX stream_messages_by_message ON stream_message_membership(creator_account_id,message_id);
CREATE INDEX stream_messages_by_chat ON stream_message_membership(creator_account_id,chat_id);
CREATE INDEX stream_chats_by_chat ON stream_chat_membership(creator_account_id,chat_id);

-- Keep a distinct reference per scope and event. Event identity spans the full stream key.
CREATE TABLE raw_event_references (
    creator_account_id TEXT NOT NULL,
    scope_kind TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    agent_installation_id TEXT NOT NULL,
    agent_stream_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    PRIMARY KEY (creator_account_id,scope_kind,scope_key,agent_installation_id,agent_stream_id,event_id),
    FOREIGN KEY (creator_account_id,agent_installation_id,agent_stream_id,event_id)
        REFERENCES raw_ingest_events(creator_account_id,agent_installation_id,agent_stream_id,event_id)
        ON DELETE CASCADE ON UPDATE CASCADE
) WITHOUT ROWID;

CREATE VIEW raw_event_scopes AS
SELECT e.creator_account_id,
       CASE WHEN j.key='message_id' THEN 'message'
            WHEN j.key IN ('chat_id','conversation_id') THEN 'conversation'
            ELSE 'participant' END AS scope_kind,
       CAST(j.value AS TEXT) AS scope_key,
       e.agent_installation_id,e.agent_stream_id,e.event_id
FROM raw_ingest_events AS e CROSS JOIN json_tree(e.event_json) AS j
WHERE j.key IN ('message_id','chat_id','conversation_id','sender_platform_user_id','platform_user_id')
  AND j.value IS NOT NULL;

INSERT INTO raw_event_references SELECT DISTINCT * FROM raw_event_scopes;

CREATE INDEX raw_references_by_event ON raw_event_references(
    creator_account_id,agent_installation_id,agent_stream_id,event_id
);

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
                  AND scope_kind='account' AND scope_key='*')
          OR EXISTS (
              SELECT 1 FROM raw_event_references AS r
              WHERE r.creator_account_id=NEW.creator_account_id AND r.agent_installation_id=NEW.agent_installation_id
                AND r.agent_stream_id=NEW.agent_stream_id AND r.event_id=NEW.event_id
                AND (
                    EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=r.creator_account_id
                            AND scope_kind=r.scope_kind AND scope_key=r.scope_key)
                    OR (r.scope_kind='conversation' AND EXISTS (
                        SELECT 1 FROM participant_deletion_chat_scopes
                        WHERE creator_account_id=r.creator_account_id AND chat_id=r.scope_key
                    ))
                )
          )
      );
END;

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
                  AND scope_kind='account' AND scope_key='*')
          OR EXISTS (
              SELECT 1 FROM raw_event_references AS r
              WHERE r.creator_account_id=NEW.creator_account_id AND r.agent_installation_id=NEW.agent_installation_id
                AND r.agent_stream_id=NEW.agent_stream_id AND r.event_id=NEW.event_id
                AND (
                    EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=r.creator_account_id
                            AND scope_kind=r.scope_kind AND scope_key=r.scope_key)
                    OR (r.scope_kind='conversation' AND EXISTS (
                        SELECT 1 FROM participant_deletion_chat_scopes
                        WHERE creator_account_id=r.creator_account_id AND chat_id=r.scope_key
                    ))
                )
          )
      );
END;

-- A staged copy can disagree with the canonical chat or sender.
CREATE VIEW retention_snapshot_conversations AS
SELECT creator_account_id,chat_id,agent_installation_id,agent_stream_id,snapshot_id
FROM snapshot_message_records INDEXED BY snapshot_message_chat
WHERE is_tombstone=0
UNION ALL
SELECT creator_account_id,chat_id,agent_installation_id,agent_stream_id,snapshot_id
FROM snapshot_chat_records INDEXED BY snapshot_chat_identity
UNION ALL
SELECT m.creator_account_id,m.chat_id,s.agent_installation_id,s.agent_stream_id,s.snapshot_id
FROM account_messages AS m INDEXED BY account_messages_queue_conversation
CROSS JOIN snapshot_message_records AS s INDEXED BY snapshot_message_identity
USING(creator_account_id,message_id);

-- Resolve whole uploads before pruning staged records, independent of trigger order.
CREATE VIEW retention_snapshot_scopes AS
SELECT creator_account_id,'message' AS scope_kind,message_id AS scope_key,
       agent_installation_id,agent_stream_id,snapshot_id FROM snapshot_message_records INDEXED BY snapshot_message_identity
UNION ALL
SELECT creator_account_id,'conversation',chat_id,agent_installation_id,agent_stream_id,snapshot_id
FROM retention_snapshot_conversations
UNION ALL
SELECT m.creator_account_id,'participant',m.sender_platform_user_id,s.agent_installation_id,s.agent_stream_id,s.snapshot_id
FROM account_messages AS m INDEXED BY canonical_change_fan_messages
CROSS JOIN snapshot_message_records AS s INDEXED BY snapshot_message_identity
USING(creator_account_id,message_id)
UNION ALL
SELECT c.creator_account_id,'participant',c.platform_user_id,s.agent_installation_id,s.agent_stream_id,s.snapshot_id
FROM account_chats AS c INDEXED BY canonical_change_fan_chats
CROSS JOIN snapshot_chat_records AS s INDEXED BY snapshot_chat_identity USING(creator_account_id,chat_id)
UNION ALL
SELECT c.creator_account_id,'participant',c.platform_user_id,s.agent_installation_id,s.agent_stream_id,s.snapshot_id
FROM account_chats AS c INDEXED BY canonical_change_fan_chats
CROSS JOIN snapshot_message_records AS s INDEXED BY snapshot_message_chat USING(creator_account_id,chat_id)
WHERE s.is_tombstone=0
UNION ALL
SELECT c.creator_account_id,'participant',c.platform_user_id,s.agent_installation_id,s.agent_stream_id,s.snapshot_id
FROM account_chats AS c INDEXED BY canonical_change_fan_chats
CROSS JOIN account_messages AS m INDEXED BY account_messages_queue_conversation USING(creator_account_id,chat_id)
CROSS JOIN snapshot_message_records AS s INDEXED BY snapshot_message_identity
ON s.creator_account_id=m.creator_account_id AND s.message_id=m.message_id;

DROP TRIGGER participant_deletion_chat_scope_scrub;
CREATE TRIGGER participant_deletion_chat_scope_scrub
AFTER INSERT ON participant_deletion_chat_scopes
BEGIN
    DELETE FROM raw_ingest_events WHERE rowid IN (
        SELECT e.rowid FROM raw_event_references AS r CROSS JOIN raw_ingest_events AS e
        USING(creator_account_id,agent_installation_id,agent_stream_id,event_id)
        WHERE r.creator_account_id=NEW.creator_account_id AND r.scope_kind='conversation' AND r.scope_key=NEW.chat_id
    );
    DELETE FROM committed_snapshots WHERE (creator_account_id,agent_installation_id,agent_stream_id,snapshot_id) IN (
        SELECT creator_account_id,agent_installation_id,agent_stream_id,snapshot_id
        FROM retention_snapshot_conversations AS s
        WHERE s.creator_account_id=NEW.creator_account_id AND s.chat_id=NEW.chat_id
    );
    DELETE FROM snapshot_uploads WHERE (creator_account_id,agent_installation_id,agent_stream_id,snapshot_id) IN (
        SELECT creator_account_id,agent_installation_id,agent_stream_id,snapshot_id
        FROM retention_snapshot_conversations AS s
        WHERE s.creator_account_id=NEW.creator_account_id AND s.chat_id=NEW.chat_id
    );
    DELETE FROM stream_message_membership
     WHERE creator_account_id=NEW.creator_account_id AND chat_id=NEW.chat_id;

    DELETE FROM stream_chat_membership
     WHERE creator_account_id=NEW.creator_account_id AND chat_id=NEW.chat_id;

    DELETE FROM account_messages
     WHERE creator_account_id=NEW.creator_account_id AND chat_id=NEW.chat_id;

    DELETE FROM account_chats
     WHERE creator_account_id=NEW.creator_account_id AND chat_id=NEW.chat_id;
END;

DROP TRIGGER deletion_barrier_scrub_raw_ingest_insert;
DROP TRIGGER deletion_barrier_scrub_stream_membership_insert;
CREATE TRIGGER deletion_barrier_scrub_insert
AFTER INSERT ON deletion_barriers
BEGIN
    DELETE FROM raw_ingest_events WHERE rowid IN (
        SELECT e.rowid FROM raw_event_references AS r CROSS JOIN raw_ingest_events AS e
        USING(creator_account_id,agent_installation_id,agent_stream_id,event_id)
        WHERE r.creator_account_id=NEW.creator_account_id AND r.scope_kind=NEW.scope_kind AND r.scope_key=NEW.scope_key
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

    DELETE FROM snapshot_message_records
    WHERE NEW.scope_kind='participant' AND creator_account_id=NEW.creator_account_id AND sender_platform_user_id=NEW.scope_key;
    DELETE FROM snapshot_message_records WHERE rowid IN (
        SELECT m.rowid FROM snapshot_chat_records AS c INDEXED BY snapshot_chat_participant
        CROSS JOIN snapshot_message_records AS m INDEXED BY snapshot_messages_by_chat
        USING(creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,chat_id)
        WHERE NEW.scope_kind='participant' AND c.creator_account_id=NEW.creator_account_id AND c.platform_user_id=NEW.scope_key
          AND m.is_tombstone=0
    );
    DELETE FROM snapshot_chat_records
    WHERE NEW.scope_kind='participant' AND creator_account_id=NEW.creator_account_id AND platform_user_id=NEW.scope_key;
    DELETE FROM stream_message_membership
    WHERE NEW.scope_kind='message' AND creator_account_id=NEW.creator_account_id AND message_id=NEW.scope_key;
    DELETE FROM stream_message_membership
    WHERE NEW.scope_kind='conversation' AND creator_account_id=NEW.creator_account_id AND chat_id=NEW.scope_key;
    DELETE FROM stream_chat_membership
    WHERE NEW.scope_kind='conversation' AND creator_account_id=NEW.creator_account_id AND chat_id=NEW.scope_key;
    DELETE FROM raw_ingest_events WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
    DELETE FROM committed_snapshots WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
    DELETE FROM snapshot_uploads WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
    DELETE FROM stream_message_membership WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
    DELETE FROM stream_chat_membership WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
END;

DROP TRIGGER deletion_barrier_scrub_raw_ingest_update;
DROP TRIGGER deletion_barrier_scrub_stream_membership_update;
CREATE TRIGGER deletion_barrier_scrub_update
AFTER UPDATE OF creator_account_id,scope_kind,scope_key,deletion_revision,deleted_at ON deletion_barriers
BEGIN
    DELETE FROM raw_ingest_events WHERE rowid IN (
        SELECT e.rowid FROM raw_event_references AS r CROSS JOIN raw_ingest_events AS e
        USING(creator_account_id,agent_installation_id,agent_stream_id,event_id)
        WHERE r.creator_account_id=NEW.creator_account_id AND r.scope_kind=NEW.scope_kind AND r.scope_key=NEW.scope_key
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

    DELETE FROM snapshot_message_records
    WHERE NEW.scope_kind='participant' AND creator_account_id=NEW.creator_account_id AND sender_platform_user_id=NEW.scope_key;
    DELETE FROM snapshot_message_records WHERE rowid IN (
        SELECT m.rowid FROM snapshot_chat_records AS c INDEXED BY snapshot_chat_participant
        CROSS JOIN snapshot_message_records AS m INDEXED BY snapshot_messages_by_chat
        USING(creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,chat_id)
        WHERE NEW.scope_kind='participant' AND c.creator_account_id=NEW.creator_account_id AND c.platform_user_id=NEW.scope_key
          AND m.is_tombstone=0
    );
    DELETE FROM snapshot_chat_records
    WHERE NEW.scope_kind='participant' AND creator_account_id=NEW.creator_account_id AND platform_user_id=NEW.scope_key;
    DELETE FROM stream_message_membership
    WHERE NEW.scope_kind='message' AND creator_account_id=NEW.creator_account_id AND message_id=NEW.scope_key;
    DELETE FROM stream_message_membership
    WHERE NEW.scope_kind='conversation' AND creator_account_id=NEW.creator_account_id AND chat_id=NEW.scope_key;
    DELETE FROM stream_chat_membership
    WHERE NEW.scope_kind='conversation' AND creator_account_id=NEW.creator_account_id AND chat_id=NEW.scope_key;
    DELETE FROM raw_ingest_events WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
    DELETE FROM committed_snapshots WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
    DELETE FROM snapshot_uploads WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
    DELETE FROM stream_message_membership WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
    DELETE FROM stream_chat_membership WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
END;

DROP TRIGGER deletion_barrier_guard_chat_insert;
CREATE TRIGGER deletion_barrier_guard_chat_insert
BEFORE INSERT ON account_chats
WHEN NEW.lifecycle_origin='ordinary' AND (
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

DROP TRIGGER deletion_barrier_guard_message_insert;
CREATE TRIGGER deletion_barrier_guard_message_insert
BEFORE INSERT ON account_messages
WHEN NEW.lifecycle_origin='ordinary' AND (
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

DROP TRIGGER deletion_barrier_guard_snapshot_chat_insert;
CREATE TRIGGER deletion_barrier_guard_snapshot_chat_insert
BEFORE INSERT ON snapshot_chat_records
WHEN (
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
WHEN (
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

DROP TRIGGER knowledge_result_barrier_wide_insert;
CREATE TRIGGER knowledge_result_barrier_wide_insert
AFTER INSERT ON deletion_barriers
WHEN NEW.scope_kind IN ('account','conversation')
BEGIN
    INSERT INTO knowledge_retiring
    SELECT DISTINCT r.job_id FROM knowledge_result_locations AS r
    CROSS JOIN account_messages AS m USING(creator_account_id,message_id)
    WHERE NEW.scope_kind='conversation' AND r.creator_account_id=NEW.creator_account_id AND r.conversation_id=NEW.scope_key
      AND (m.lifecycle_origin!='creator_import' OR m.lifecycle_started_at IS NULL OR NEW.deleted_at>=m.lifecycle_started_at);
    INSERT INTO knowledge_retiring
    SELECT DISTINCT r.job_id FROM knowledge_result_locations AS r
    CROSS JOIN account_messages AS m USING(creator_account_id,message_id)
    WHERE NEW.scope_kind='account' AND r.creator_account_id=NEW.creator_account_id AND NEW.scope_key='*'
      AND (m.lifecycle_origin!='creator_import' OR m.lifecycle_started_at IS NULL OR NEW.deleted_at>=m.lifecycle_started_at);
END;

DROP TRIGGER knowledge_result_barrier_wide_update;
CREATE TRIGGER knowledge_result_barrier_wide_update
AFTER UPDATE OF creator_account_id,scope_kind,scope_key,deleted_at ON deletion_barriers
WHEN NEW.scope_kind IN ('account','conversation')
BEGIN
    INSERT INTO knowledge_retiring
    SELECT DISTINCT r.job_id FROM knowledge_result_locations AS r
    CROSS JOIN account_messages AS m USING(creator_account_id,message_id)
    WHERE NEW.scope_kind='conversation' AND r.creator_account_id=NEW.creator_account_id AND r.conversation_id=NEW.scope_key
      AND (m.lifecycle_origin!='creator_import' OR m.lifecycle_started_at IS NULL OR NEW.deleted_at>=m.lifecycle_started_at);
    INSERT INTO knowledge_retiring
    SELECT DISTINCT r.job_id FROM knowledge_result_locations AS r
    CROSS JOIN account_messages AS m USING(creator_account_id,message_id)
    WHERE NEW.scope_kind='account' AND r.creator_account_id=NEW.creator_account_id AND NEW.scope_key='*'
      AND (m.lifecycle_origin!='creator_import' OR m.lifecycle_started_at IS NULL OR NEW.deleted_at>=m.lifecycle_started_at);
END;
