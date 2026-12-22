-- Stream membership rows have no reader. The tables and their maintenance are removed.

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
    DELETE FROM account_messages
     WHERE creator_account_id=NEW.creator_account_id AND chat_id=NEW.chat_id;

    DELETE FROM account_chats
     WHERE creator_account_id=NEW.creator_account_id AND chat_id=NEW.chat_id;
END;

DROP TRIGGER deletion_barrier_scrub_insert;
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
    DELETE FROM raw_ingest_events WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
    DELETE FROM committed_snapshots WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
    DELETE FROM snapshot_uploads WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
END;

DROP TRIGGER deletion_barrier_scrub_update;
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
    DELETE FROM raw_ingest_events WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
    DELETE FROM committed_snapshots WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
    DELETE FROM snapshot_uploads WHERE NEW.scope_kind='account' AND creator_account_id=NEW.creator_account_id;
END;

DROP TABLE stream_message_membership;
DROP TABLE stream_chat_membership;
