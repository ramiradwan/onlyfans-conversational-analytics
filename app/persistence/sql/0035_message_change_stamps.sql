-- Keep the conversation scope and the address that changed in one revision stamp.
-- A blank address denotes a change to the conversation or account itself.
DROP TRIGGER canonical_change_queue;
DROP TRIGGER canonical_change_account_heads_insert;
DROP TRIGGER canonical_change_account_messages_insert;
DROP TRIGGER canonical_change_account_messages_update;
DROP TRIGGER canonical_change_account_messages_delete;

CREATE TEMP TABLE saved_stamps AS SELECT * FROM canonical_change_record;
DROP TABLE canonical_change_record;

CREATE TABLE canonical_change_record (
    creator_account_id TEXT NOT NULL,
    scope TEXT NOT NULL CHECK (scope IN ('account','conversation')),
    scope_key TEXT NOT NULL CHECK (scope <> 'account' OR scope_key = ''),
    revision INTEGER NOT NULL CHECK (revision >= 0),
    is_removed INTEGER NOT NULL CHECK (is_removed IN (0,1)),
    pending_from INTEGER REFERENCES canonical_change_unpublished(revision) DEFERRABLE INITIALLY DEFERRED,
    locator INTEGER NOT NULL DEFAULT '',
    inserted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (creator_account_id, scope, scope_key, locator)
) WITHOUT ROWID;

CREATE INDEX canonical_change_revision
    ON canonical_change_record(creator_account_id, revision, scope, scope_key)
    WHERE pending_from IS NULL;

CREATE INDEX canonical_change_pending
    ON canonical_change_record(creator_account_id, pending_from)
    WHERE pending_from IS NOT NULL;

INSERT INTO canonical_change_record(creator_account_id,scope,scope_key,revision,is_removed,pending_from)
    SELECT * FROM saved_stamps;
DROP TABLE saved_stamps;

CREATE TRIGGER canonical_change_queue INSTEAD OF INSERT ON canonical_change_requests
BEGIN
    INSERT INTO canonical_change_record(creator_account_id,scope,scope_key,revision,is_removed,pending_from)
    SELECT h.creator_account_id,NEW.scope,NEW.scope_key,0,
           NEW.scope='conversation' AND NOT EXISTS (
               SELECT 1 FROM account_chats AS c
               WHERE c.creator_account_id=h.creator_account_id AND c.chat_id=NEW.scope_key AND c.is_deleted=0
           ),h.canonical_revision
    FROM account_heads AS h WHERE h.creator_account_id=NEW.creator_account_id
    ON CONFLICT DO UPDATE SET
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
    INSERT INTO canonical_change_record(creator_account_id,scope,scope_key,revision,is_removed,pending_from) VALUES (NEW.creator_account_id,'account','',0,0,-1);
END;

CREATE TRIGGER canonical_change_account_messages_insert
AFTER INSERT ON account_messages
BEGIN
    INSERT INTO canonical_change_record
    SELECT creator_account_id,'conversation',NEW.chat_id,0,0,canonical_revision,NEW.rowid,1
    FROM account_heads WHERE creator_account_id=NEW.creator_account_id
    ON CONFLICT DO UPDATE SET pending_from=coalesce(pending_from,excluded.pending_from),inserted=0
    WHERE pending_from IS NULL OR inserted=1;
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
AFTER UPDATE OF rowid,_rowid_,oid,creator_account_id,chat_id,message_id,sender_platform_user_id,text,sent_at,direction,upstream_updated_at,content_hash,winning_stream_epoch,winning_source_seq,is_deleted,lifecycle_origin,lifecycle_started_at,event_kind_json,updated_at ON account_messages
WHEN NEW.rowid IS NOT OLD.rowid OR NEW.creator_account_id IS NOT OLD.creator_account_id OR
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
    INSERT INTO canonical_change_record
    SELECT creator_account_id,'conversation',OLD.chat_id,0,0,canonical_revision,OLD.rowid,0
    FROM account_heads WHERE creator_account_id=OLD.creator_account_id
    ON CONFLICT DO UPDATE SET pending_from=coalesce(pending_from,excluded.pending_from),inserted=0
    WHERE pending_from IS NULL OR inserted=1;
    INSERT INTO canonical_change_record
    SELECT creator_account_id,'conversation',NEW.chat_id,0,0,canonical_revision,NEW.rowid,1
    FROM account_heads WHERE creator_account_id=NEW.creator_account_id
      AND (NEW.rowid IS NOT OLD.rowid OR NEW.creator_account_id IS NOT OLD.creator_account_id OR
           NEW.chat_id IS NOT OLD.chat_id)
    ON CONFLICT DO UPDATE SET pending_from=coalesce(pending_from,excluded.pending_from),inserted=0;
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
    INSERT INTO canonical_change_record
    SELECT creator_account_id,'conversation',OLD.chat_id,0,0,canonical_revision,OLD.rowid,0
    FROM account_heads WHERE creator_account_id=OLD.creator_account_id
      AND NOT EXISTS (
          SELECT 1 FROM canonical_change_record WHERE creator_account_id=OLD.creator_account_id
              AND scope='conversation' AND scope_key=OLD.chat_id AND locator=OLD.rowid
              AND pending_from IS NOT NULL AND inserted=0)
      -- A whole-chat scrub already removes the chat. An import can outlive a barrier.
      AND (OLD.lifecycle_origin!='ordinary' OR (
          NOT EXISTS (SELECT 1 FROM deletion_barriers WHERE creator_account_id=OLD.creator_account_id
                      AND scope_kind='conversation' AND scope_key=OLD.chat_id)
      AND NOT EXISTS (SELECT 1 FROM participant_deletion_chat_scopes WHERE creator_account_id=OLD.creator_account_id
                      AND chat_id=OLD.chat_id)))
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

CREATE INDEX account_messages_removed ON account_messages(creator_account_id)
    WHERE is_deleted=1;

DROP TRIGGER canonical_change_deletion_barriers_insert;

CREATE TRIGGER canonical_change_deletion_barriers_insert
BEFORE INSERT ON deletion_barriers
WHEN NOT EXISTS (SELECT 1 FROM deletion_barriers
                 WHERE creator_account_id=NEW.creator_account_id AND scope_kind=NEW.scope_kind AND scope_key=NEW.scope_key)
BEGIN
    INSERT INTO canonical_change_record
    SELECT NEW.creator_account_id,
           CASE WHEN NEW.scope_kind='conversation' OR coalesce(m.chat_id,t.chat_id) IS NOT NULL
                THEN 'conversation' ELSE 'account' END,
           CASE WHEN NEW.scope_kind='conversation' THEN NEW.scope_key ELSE coalesce(m.chat_id,t.chat_id,'') END,
           0,0,h.canonical_revision,coalesce(m.rowid,''),0
    FROM account_heads h
    LEFT JOIN account_messages AS m
      ON NEW.scope_kind='message' AND m.creator_account_id=NEW.creator_account_id AND m.message_id=NEW.scope_key
    LEFT JOIN entity_tombstones AS t
      ON NEW.scope_kind='message' AND m.chat_id IS NULL AND t.creator_account_id=NEW.creator_account_id
     AND t.entity_kind='message' AND t.entity_id=NEW.scope_key
    WHERE h.creator_account_id=NEW.creator_account_id
    ON CONFLICT DO UPDATE SET pending_from=coalesce(pending_from,excluded.pending_from),inserted=0
    WHERE pending_from IS NULL OR inserted=1;
END;

-- Only unconsumed addresses participate in publication cleanup.
CREATE INDEX canonical_change_locations
    ON canonical_change_record(creator_account_id, scope, scope_key, revision)
    WHERE pending_from IS NULL AND locator!='';

CREATE TRIGGER canonical_change_consume_locations
AFTER UPDATE OF state ON analytics_projection_activation_intents
WHEN NEW.state='completed' OR (OLD.state='completed' AND NOT EXISTS (
    SELECT 1 FROM analytics_projection_activation_intents
    WHERE creator_account_id=NEW.creator_account_id AND witness_sequence>NEW.witness_sequence
      AND state IN ('reserved','completed')
))
BEGIN
    -- Older cuts still need the latest conversation revision after its last message leaves.
    INSERT INTO canonical_change_record(creator_account_id,scope,scope_key,revision,is_removed)
    SELECT creator_account_id,scope,scope_key,max(revision),NOT EXISTS (
        SELECT 1 FROM account_chats WHERE creator_account_id=NEW.creator_account_id
            AND chat_id=scope_key AND is_deleted=0
    )
    FROM canonical_change_record INDEXED BY canonical_change_locations
    WHERE creator_account_id=NEW.creator_account_id AND pending_from IS NULL AND locator!=''
      AND (revision<=NEW.canonical_revision OR NEW.state='cancelled')
    GROUP BY scope,scope_key
    ON CONFLICT DO UPDATE SET revision=excluded.revision
    WHERE revision<excluded.revision;
    DELETE FROM canonical_change_record WHERE (creator_account_id,scope,scope_key,locator) IN (
        SELECT creator_account_id,scope,scope_key,locator
        FROM canonical_change_record INDEXED BY canonical_change_locations
        WHERE creator_account_id=NEW.creator_account_id AND pending_from IS NULL AND locator!=''
          AND (revision<=NEW.canonical_revision OR NEW.state='cancelled')
    );
END;
