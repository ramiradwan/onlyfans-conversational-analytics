-- Each account starts a new epoch on installation, restore, head creation or deletion,
-- a revision rewind, or an account id change. Stamps only describe the current epoch.
-- Conversation stamps include removals with a known chat. The latest stamp survives removal.
-- Account scope covers account_heads (membership and rewinds restart the epoch),
-- account_coverage_heads selection, coverage_generations metadata, account and participant
-- deletion_barriers, and message barriers or entity_tombstones with no known chat.
-- An account stamp describes only changes to these rows within the epoch.
CREATE TABLE canonical_change_epochs (
    creator_account_id TEXT PRIMARY KEY,
    epoch BLOB NOT NULL CHECK (length(epoch)=16)
) WITHOUT ROWID;

INSERT INTO canonical_change_epochs SELECT creator_account_id,randomblob(16) FROM account_heads;

-- No pending marker can have a parent at commit.
CREATE TABLE canonical_change_unpublished (
    revision INTEGER PRIMARY KEY CHECK (0)
);

CREATE TABLE canonical_change_record (
    creator_account_id TEXT NOT NULL,
    scope TEXT NOT NULL CHECK (scope IN ('account','conversation')),
    scope_key TEXT NOT NULL CHECK (scope <> 'account' OR scope_key = ''),
    revision INTEGER NOT NULL CHECK (revision >= 0),
    is_removed INTEGER NOT NULL CHECK (is_removed IN (0,1)),
    pending_from INTEGER REFERENCES canonical_change_unpublished(revision) DEFERRABLE INITIALLY DEFERRED,
    PRIMARY KEY (creator_account_id, scope, scope_key)
) WITHOUT ROWID;

CREATE INDEX canonical_change_revision
    ON canonical_change_record(creator_account_id, revision, scope, scope_key)
    WHERE pending_from IS NULL;

CREATE INDEX canonical_change_pending
    ON canonical_change_record(creator_account_id, pending_from)
    WHERE pending_from IS NOT NULL;

CREATE INDEX canonical_change_fan_chats ON account_chats(creator_account_id, platform_user_id, chat_id);

CREATE INDEX canonical_change_fan_messages
    ON account_messages(creator_account_id, sender_platform_user_id, lifecycle_origin, lifecycle_started_at, chat_id);

CREATE VIEW canonical_change_requests(creator_account_id, scope, scope_key) AS
SELECT NULL,NULL,NULL WHERE 0;

CREATE TRIGGER canonical_change_queue INSTEAD OF INSERT ON canonical_change_requests
BEGIN
    INSERT INTO canonical_change_record
    SELECT h.creator_account_id,NEW.scope,NEW.scope_key,0,
           NEW.scope='conversation' AND NOT EXISTS (
               SELECT 1 FROM account_chats AS c
               WHERE c.creator_account_id=h.creator_account_id AND c.chat_id=NEW.scope_key AND c.is_deleted=0
           ),h.canonical_revision
    FROM account_heads AS h WHERE h.creator_account_id=NEW.creator_account_id
    ON CONFLICT(creator_account_id,scope,scope_key) DO UPDATE SET
        is_removed=excluded.is_removed,
        pending_from=coalesce(pending_from,excluded.pending_from)
    WHERE pending_from IS NULL OR is_removed IS NOT excluded.is_removed;
END;

CREATE TRIGGER canonical_change_account_heads_insert AFTER INSERT ON account_heads
BEGIN
    DELETE FROM canonical_change_record WHERE creator_account_id=NEW.creator_account_id;
    INSERT INTO canonical_change_epochs VALUES (NEW.creator_account_id,randomblob(16))
    ON CONFLICT(creator_account_id) DO UPDATE SET epoch=excluded.epoch;
    -- The initial revision already covers this transaction. Discard this marker at publication.
    INSERT INTO canonical_change_record VALUES (NEW.creator_account_id,'account','',0,0,-1);
END;

CREATE TRIGGER canonical_change_account_heads_update
AFTER UPDATE OF creator_account_id,canonical_revision,view_revision ON account_heads
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.canonical_revision<OLD.canonical_revision
BEGIN
    DELETE FROM canonical_change_record WHERE creator_account_id IN (OLD.creator_account_id,NEW.creator_account_id);
    UPDATE canonical_change_epochs SET epoch=randomblob(16) WHERE creator_account_id=OLD.creator_account_id;
    INSERT INTO canonical_change_epochs
    SELECT NEW.creator_account_id,randomblob(16) WHERE NEW.creator_account_id IS NOT OLD.creator_account_id
    ON CONFLICT(creator_account_id) DO UPDATE SET epoch=excluded.epoch;
END;

CREATE TRIGGER canonical_change_account_heads_delete AFTER DELETE ON account_heads
BEGIN
    DELETE FROM canonical_change_record WHERE creator_account_id=OLD.creator_account_id;
    UPDATE canonical_change_epochs SET epoch=randomblob(16) WHERE creator_account_id=OLD.creator_account_id;
END;

CREATE TRIGGER canonical_change_account_chats_insert
AFTER INSERT ON account_chats
BEGIN
    INSERT INTO canonical_change_requests VALUES (NEW.creator_account_id,'conversation',NEW.chat_id);
END;

CREATE TRIGGER canonical_change_account_chats_update
AFTER UPDATE OF creator_account_id,chat_id,platform_user_id,display_name,upstream_updated_at,is_deleted ON account_chats
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.chat_id IS NOT OLD.chat_id OR
     NEW.platform_user_id IS NOT OLD.platform_user_id OR
     NEW.display_name IS NOT OLD.display_name OR
     NEW.upstream_updated_at IS NOT OLD.upstream_updated_at OR
     NEW.is_deleted IS NOT OLD.is_deleted
BEGIN
    INSERT INTO canonical_change_requests VALUES (OLD.creator_account_id,'conversation',OLD.chat_id);
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,'conversation',NEW.chat_id
    WHERE NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.chat_id IS NOT OLD.chat_id;
END;

CREATE TRIGGER canonical_change_account_chats_delete
AFTER DELETE ON account_chats
BEGIN
    INSERT INTO canonical_change_requests VALUES (OLD.creator_account_id,'conversation',OLD.chat_id);
END;

CREATE TRIGGER canonical_change_account_messages_insert
AFTER INSERT ON account_messages
BEGIN
    INSERT INTO canonical_change_requests VALUES (NEW.creator_account_id,'conversation',NEW.chat_id);
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,CASE WHEN t.chat_id IS NULL THEN 'account' ELSE 'conversation' END,
           coalesce(t.chat_id,'')
    FROM (SELECT 1) LEFT JOIN entity_tombstones AS t
      ON t.creator_account_id=NEW.creator_account_id AND t.entity_kind='message' AND t.entity_id=NEW.message_id
    WHERE t.chat_id IS NOT NEW.chat_id
      AND (t.entity_id IS NOT NULL OR EXISTS (
          SELECT 1 FROM deletion_barriers AS b
          WHERE b.creator_account_id=NEW.creator_account_id AND b.scope_kind='message' AND b.scope_key=NEW.message_id
      ));
END;

CREATE TRIGGER canonical_change_account_messages_update
AFTER UPDATE OF creator_account_id,chat_id,message_id,sender_platform_user_id,text,sent_at,direction,upstream_updated_at,content_hash,winning_stream_epoch,winning_source_seq,is_deleted,lifecycle_origin,lifecycle_started_at,event_kind_json,updated_at ON account_messages
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.chat_id IS NOT OLD.chat_id OR
     NEW.message_id IS NOT OLD.message_id OR
     NEW.sender_platform_user_id IS NOT OLD.sender_platform_user_id OR
     NEW.text IS NOT OLD.text OR
     NEW.sent_at IS NOT OLD.sent_at OR
     NEW.direction IS NOT OLD.direction OR
     NEW.upstream_updated_at IS NOT OLD.upstream_updated_at OR
     NEW.content_hash IS NOT OLD.content_hash OR
     NEW.winning_stream_epoch IS NOT OLD.winning_stream_epoch OR
     NEW.winning_source_seq IS NOT OLD.winning_source_seq OR
     NEW.is_deleted IS NOT OLD.is_deleted OR
     NEW.lifecycle_origin IS NOT OLD.lifecycle_origin OR
     NEW.lifecycle_started_at IS NOT OLD.lifecycle_started_at OR
     NEW.event_kind_json IS NOT OLD.event_kind_json OR
     (NEW.sent_at IS NULL AND NEW.updated_at IS NOT OLD.updated_at)
BEGIN
    INSERT INTO canonical_change_requests VALUES (OLD.creator_account_id,'conversation',OLD.chat_id);
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,'conversation',NEW.chat_id
    WHERE NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.chat_id IS NOT OLD.chat_id;
    -- A removal can gain or lose its known chat when the message key moves.
    INSERT INTO canonical_change_requests
    SELECT OLD.creator_account_id,CASE WHEN t.chat_id IS NULL THEN 'account' ELSE 'conversation' END,
           coalesce(t.chat_id,'')
    FROM (SELECT 1) LEFT JOIN entity_tombstones AS t
      ON t.creator_account_id=OLD.creator_account_id AND t.entity_kind='message' AND t.entity_id=OLD.message_id
    WHERE t.chat_id IS NOT OLD.chat_id
      AND (NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.message_id IS NOT OLD.message_id)
      AND (t.entity_id IS NOT NULL OR EXISTS (
          SELECT 1 FROM deletion_barriers AS b
          WHERE b.creator_account_id=OLD.creator_account_id AND b.scope_kind='message' AND b.scope_key=OLD.message_id
      ));
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,CASE WHEN t.chat_id IS NULL THEN 'account' ELSE 'conversation' END,
           coalesce(t.chat_id,'')
    FROM (SELECT 1) LEFT JOIN entity_tombstones AS t
      ON t.creator_account_id=NEW.creator_account_id AND t.entity_kind='message' AND t.entity_id=NEW.message_id
    WHERE t.chat_id IS NOT NEW.chat_id
      AND (NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.message_id IS NOT OLD.message_id)
      AND (t.entity_id IS NOT NULL OR EXISTS (
          SELECT 1 FROM deletion_barriers AS b
          WHERE b.creator_account_id=NEW.creator_account_id AND b.scope_kind='message' AND b.scope_key=NEW.message_id
      ));
END;

CREATE TRIGGER canonical_change_account_messages_delete
AFTER DELETE ON account_messages
BEGIN
    INSERT INTO canonical_change_requests VALUES (OLD.creator_account_id,'conversation',OLD.chat_id);
    INSERT INTO canonical_change_requests
    SELECT OLD.creator_account_id,CASE WHEN t.chat_id IS NULL THEN 'account' ELSE 'conversation' END,
           coalesce(t.chat_id,'')
    FROM (SELECT 1) LEFT JOIN entity_tombstones AS t
      ON t.creator_account_id=OLD.creator_account_id AND t.entity_kind='message' AND t.entity_id=OLD.message_id
    WHERE t.chat_id IS NOT OLD.chat_id
      AND (t.entity_id IS NOT NULL OR EXISTS (
          SELECT 1 FROM deletion_barriers AS b
          WHERE b.creator_account_id=OLD.creator_account_id AND b.scope_kind='message' AND b.scope_key=OLD.message_id
      ));
END;

CREATE TRIGGER canonical_change_entity_tombstones_insert
AFTER INSERT ON entity_tombstones
BEGIN
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,
           CASE WHEN NEW.entity_kind='message' AND coalesce(m.chat_id,NEW.chat_id) IS NULL
                THEN 'account' ELSE 'conversation' END,
           CASE WHEN NEW.entity_kind='chat' THEN NEW.entity_id ELSE coalesce(m.chat_id,NEW.chat_id,'') END
    FROM (SELECT 1) LEFT JOIN account_messages AS m
      ON NEW.entity_kind='message' AND m.creator_account_id=NEW.creator_account_id AND m.message_id=NEW.entity_id;
    -- The tombstone can supply the chat for a separate message barrier.
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,'account',''
    WHERE NEW.entity_kind='message' AND NEW.chat_id IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM account_messages
                      WHERE creator_account_id=NEW.creator_account_id AND message_id=NEW.entity_id)
      AND EXISTS (SELECT 1 FROM deletion_barriers
                  WHERE creator_account_id=NEW.creator_account_id AND scope_kind='message' AND scope_key=NEW.entity_id);
END;

CREATE TRIGGER canonical_change_entity_tombstones_update
AFTER UPDATE OF creator_account_id,entity_kind,entity_id,chat_id,deleted_at ON entity_tombstones
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.entity_kind IS NOT OLD.entity_kind OR
     NEW.entity_id IS NOT OLD.entity_id OR
     NEW.chat_id IS NOT OLD.chat_id OR NEW.deleted_at IS NOT OLD.deleted_at
BEGIN
    INSERT INTO canonical_change_requests
    SELECT OLD.creator_account_id,
           CASE WHEN OLD.entity_kind='message' AND coalesce(m.chat_id,OLD.chat_id) IS NULL
                THEN 'account' ELSE 'conversation' END,
           CASE WHEN OLD.entity_kind='chat' THEN OLD.entity_id ELSE coalesce(m.chat_id,OLD.chat_id,'') END
    FROM (SELECT 1) LEFT JOIN account_messages AS m
      ON OLD.entity_kind='message' AND m.creator_account_id=OLD.creator_account_id AND m.message_id=OLD.entity_id;
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,
           CASE WHEN NEW.entity_kind='message' AND coalesce(m.chat_id,NEW.chat_id) IS NULL
                THEN 'account' ELSE 'conversation' END,
           CASE WHEN NEW.entity_kind='chat' THEN NEW.entity_id ELSE coalesce(m.chat_id,NEW.chat_id,'') END
    FROM (SELECT 1) LEFT JOIN account_messages AS m
      ON NEW.entity_kind='message' AND m.creator_account_id=NEW.creator_account_id AND m.message_id=NEW.entity_id;
    -- The tombstone can supply the chat for a separate message barrier.
    INSERT INTO canonical_change_requests
    SELECT OLD.creator_account_id,'account',''
    WHERE OLD.entity_kind='message' AND OLD.chat_id IS NOT NULL
      AND (NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.entity_kind IS NOT OLD.entity_kind
           OR NEW.entity_id IS NOT OLD.entity_id)
      AND NOT EXISTS (SELECT 1 FROM account_messages
                      WHERE creator_account_id=OLD.creator_account_id AND message_id=OLD.entity_id)
      AND EXISTS (SELECT 1 FROM deletion_barriers
                  WHERE creator_account_id=OLD.creator_account_id AND scope_kind='message' AND scope_key=OLD.entity_id);
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,'account',''
    WHERE NEW.entity_kind='message' AND NEW.chat_id IS NOT NULL
      AND (NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.entity_kind IS NOT OLD.entity_kind
           OR NEW.entity_id IS NOT OLD.entity_id)
      AND NOT EXISTS (SELECT 1 FROM account_messages
                      WHERE creator_account_id=NEW.creator_account_id AND message_id=NEW.entity_id)
      AND EXISTS (SELECT 1 FROM deletion_barriers
                  WHERE creator_account_id=NEW.creator_account_id AND scope_kind='message' AND scope_key=NEW.entity_id);
END;

CREATE TRIGGER canonical_change_entity_tombstones_delete
AFTER DELETE ON entity_tombstones
BEGIN
    INSERT INTO canonical_change_requests
    SELECT OLD.creator_account_id,
           CASE WHEN OLD.entity_kind='message' AND coalesce(m.chat_id,OLD.chat_id) IS NULL
                THEN 'account' ELSE 'conversation' END,
           CASE WHEN OLD.entity_kind='chat' THEN OLD.entity_id ELSE coalesce(m.chat_id,OLD.chat_id,'') END
    FROM (SELECT 1) LEFT JOIN account_messages AS m
      ON OLD.entity_kind='message' AND m.creator_account_id=OLD.creator_account_id AND m.message_id=OLD.entity_id;
    -- The tombstone can supply the chat for a separate message barrier.
    INSERT INTO canonical_change_requests
    SELECT OLD.creator_account_id,'account',''
    WHERE OLD.entity_kind='message' AND OLD.chat_id IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM account_messages
                      WHERE creator_account_id=OLD.creator_account_id AND message_id=OLD.entity_id)
      AND EXISTS (SELECT 1 FROM deletion_barriers
                  WHERE creator_account_id=OLD.creator_account_id AND scope_kind='message' AND scope_key=OLD.entity_id);
END;

-- Record the barrier before its existing AFTER triggers allocate the revision.

CREATE TRIGGER canonical_change_deletion_barriers_insert
BEFORE INSERT ON deletion_barriers
WHEN NOT EXISTS (SELECT 1 FROM deletion_barriers
                 WHERE creator_account_id=NEW.creator_account_id AND scope_kind=NEW.scope_kind AND scope_key=NEW.scope_key)
BEGIN
    INSERT INTO canonical_change_requests
    SELECT b.creator_account_id,
           CASE WHEN b.scope_kind='conversation' OR coalesce(m.chat_id,t.chat_id) IS NOT NULL
                THEN 'conversation' ELSE 'account' END,
           CASE WHEN b.scope_kind='conversation' THEN b.scope_key ELSE coalesce(m.chat_id,t.chat_id,'') END
    FROM (SELECT NEW.creator_account_id AS creator_account_id,NEW.scope_kind AS scope_kind,NEW.scope_key AS scope_key) AS b
    LEFT JOIN account_messages AS m
      ON b.scope_kind='message' AND m.creator_account_id=b.creator_account_id AND m.message_id=b.scope_key
    LEFT JOIN entity_tombstones AS t
      ON b.scope_kind='message' AND m.chat_id IS NULL AND t.creator_account_id=b.creator_account_id
     AND t.entity_kind='message' AND t.entity_id=b.scope_key;
END;

CREATE TRIGGER canonical_change_deletion_barriers_update
BEFORE UPDATE OF creator_account_id,scope_kind,scope_key,deleted_at,deletion_revision,provenance ON deletion_barriers
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.scope_kind IS NOT OLD.scope_kind OR
     NEW.scope_key IS NOT OLD.scope_key OR
     NEW.deleted_at IS NOT OLD.deleted_at OR
     NEW.deletion_revision IS NOT OLD.deletion_revision OR
     NEW.provenance IS NOT OLD.provenance
BEGIN
    INSERT INTO canonical_change_requests
    SELECT b.creator_account_id,
           CASE WHEN b.scope_kind='conversation' OR coalesce(m.chat_id,t.chat_id) IS NOT NULL
                THEN 'conversation' ELSE 'account' END,
           CASE WHEN b.scope_kind='conversation' THEN b.scope_key ELSE coalesce(m.chat_id,t.chat_id,'') END
    FROM (SELECT OLD.creator_account_id AS creator_account_id,OLD.scope_kind AS scope_kind,OLD.scope_key AS scope_key
          UNION SELECT NEW.creator_account_id,NEW.scope_kind,NEW.scope_key) AS b
    LEFT JOIN account_messages AS m
      ON b.scope_kind='message' AND m.creator_account_id=b.creator_account_id AND m.message_id=b.scope_key
    LEFT JOIN entity_tombstones AS t
      ON b.scope_kind='message' AND m.chat_id IS NULL AND t.creator_account_id=b.creator_account_id
     AND t.entity_kind='message' AND t.entity_id=b.scope_key;
END;

CREATE TRIGGER canonical_change_deletion_barriers_delete
BEFORE DELETE ON deletion_barriers
BEGIN
    INSERT INTO canonical_change_requests
    SELECT b.creator_account_id,
           CASE WHEN b.scope_kind='conversation' OR coalesce(m.chat_id,t.chat_id) IS NOT NULL
                THEN 'conversation' ELSE 'account' END,
           CASE WHEN b.scope_kind='conversation' THEN b.scope_key ELSE coalesce(m.chat_id,t.chat_id,'') END
    FROM (SELECT OLD.creator_account_id AS creator_account_id,OLD.scope_kind AS scope_kind,OLD.scope_key AS scope_key) AS b
    LEFT JOIN account_messages AS m
      ON b.scope_kind='message' AND m.creator_account_id=b.creator_account_id AND m.message_id=b.scope_key
    LEFT JOIN entity_tombstones AS t
      ON b.scope_kind='message' AND m.chat_id IS NULL AND t.creator_account_id=b.creator_account_id
     AND t.entity_kind='message' AND t.entity_id=b.scope_key;
END;

CREATE TRIGGER canonical_change_participant_deletion_chat_scopes_insert
AFTER INSERT ON participant_deletion_chat_scopes
BEGIN
    INSERT INTO canonical_change_requests VALUES (NEW.creator_account_id,'conversation',NEW.chat_id);
END;

CREATE TRIGGER canonical_change_participant_deletion_chat_scopes_update
AFTER UPDATE OF creator_account_id,participant_scope_key,chat_id,deleted_at ON participant_deletion_chat_scopes
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.participant_scope_key IS NOT OLD.participant_scope_key OR
     NEW.chat_id IS NOT OLD.chat_id OR
     NEW.deleted_at IS NOT OLD.deleted_at
BEGIN
    INSERT INTO canonical_change_requests VALUES (OLD.creator_account_id,'conversation',OLD.chat_id);
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,'conversation',NEW.chat_id
    WHERE NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.chat_id IS NOT OLD.chat_id;
END;

CREATE TRIGGER canonical_change_participant_deletion_chat_scopes_delete
AFTER DELETE ON participant_deletion_chat_scopes
BEGIN
    INSERT INTO canonical_change_requests VALUES (OLD.creator_account_id,'conversation',OLD.chat_id);
END;

CREATE TRIGGER canonical_change_account_coverage_heads_insert
AFTER INSERT ON account_coverage_heads
WHEN NEW.active_generation_id IS NOT NULL
BEGIN
    INSERT INTO canonical_change_requests VALUES (NEW.creator_account_id,'account','');
END;

CREATE TRIGGER canonical_change_account_coverage_heads_update
AFTER UPDATE OF creator_account_id,active_generation_id ON account_coverage_heads
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.active_generation_id IS NOT OLD.active_generation_id
BEGIN
    INSERT INTO canonical_change_requests
    SELECT OLD.creator_account_id,'account','' WHERE OLD.active_generation_id IS NOT NULL;
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,'account',''
    WHERE NEW.active_generation_id IS NOT NULL
      AND (OLD.active_generation_id IS NULL OR NEW.creator_account_id IS NOT OLD.creator_account_id);
END;

CREATE TRIGGER canonical_change_account_coverage_heads_delete
AFTER DELETE ON account_coverage_heads
WHEN OLD.active_generation_id IS NOT NULL
BEGIN
    INSERT INTO canonical_change_requests VALUES (OLD.creator_account_id,'account','');
END;

CREATE TRIGGER canonical_change_coverage_generations_insert
AFTER INSERT ON coverage_generations
BEGIN
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,'account','';
END;

CREATE TRIGGER canonical_change_coverage_generations_update
AFTER UPDATE OF creator_account_id,generation_id,state,as_of,inventory_ended_at,closed_at ON coverage_generations
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.generation_id IS NOT OLD.generation_id OR
     NEW.state IS NOT OLD.state OR
     NEW.as_of IS NOT OLD.as_of OR
     NEW.inventory_ended_at IS NOT OLD.inventory_ended_at OR
     NEW.closed_at IS NOT OLD.closed_at
BEGIN
    INSERT INTO canonical_change_requests
    SELECT OLD.creator_account_id,'account','';
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,'account',''
    WHERE (NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.generation_id IS NOT OLD.generation_id);
END;

CREATE TRIGGER canonical_change_coverage_generations_delete
AFTER DELETE ON coverage_generations
BEGIN
    INSERT INTO canonical_change_requests
    SELECT OLD.creator_account_id,'account','';
END;

CREATE TRIGGER canonical_change_coverage_members_insert
AFTER INSERT ON coverage_members
BEGIN
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,'conversation',NEW.conversation_id;
END;

CREATE TRIGGER canonical_change_coverage_members_update
AFTER UPDATE OF creator_account_id,generation_id,conversation_id,history_started_at,earliest_observed_at,head_reconciled_through ON coverage_members
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.generation_id IS NOT OLD.generation_id OR
     NEW.conversation_id IS NOT OLD.conversation_id OR
     NEW.history_started_at IS NOT OLD.history_started_at OR
     NEW.earliest_observed_at IS NOT OLD.earliest_observed_at OR
     NEW.head_reconciled_through IS NOT OLD.head_reconciled_through
BEGIN
    INSERT INTO canonical_change_requests
    SELECT OLD.creator_account_id,'conversation',OLD.conversation_id;
    INSERT INTO canonical_change_requests
    SELECT NEW.creator_account_id,'conversation',NEW.conversation_id
    WHERE (NEW.creator_account_id IS NOT OLD.creator_account_id OR
     NEW.generation_id IS NOT OLD.generation_id OR
     NEW.conversation_id IS NOT OLD.conversation_id);
END;

CREATE TRIGGER canonical_change_coverage_members_delete
AFTER DELETE ON coverage_members
BEGIN
    INSERT INTO canonical_change_requests
    SELECT OLD.creator_account_id,'conversation',OLD.conversation_id;
END;
