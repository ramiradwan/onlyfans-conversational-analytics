-- One bounded inventory of coalesced work. Queue and report acknowledge independently.

CREATE TABLE analytics_change_heads (
 creator_account_id TEXT PRIMARY KEY,
 change_revision INTEGER NOT NULL DEFAULT 0 CHECK(typeof(change_revision)='integer' AND change_revision>=0),
 safety_revision INTEGER NOT NULL DEFAULT 0 CHECK(typeof(safety_revision)='integer' AND safety_revision>=0),
 contribution_revision INTEGER NOT NULL DEFAULT 0 CHECK(typeof(contribution_revision)='integer' AND contribution_revision>=0),
 dirty_count INTEGER NOT NULL DEFAULT 0 CHECK(dirty_count>=0),
 findings_applied_revision INTEGER NOT NULL DEFAULT 0 CHECK(findings_applied_revision>=0),
 findings_store_id TEXT,
 queue_revision INTEGER NOT NULL DEFAULT 0 CHECK(typeof(queue_revision)='integer' AND queue_revision>=0),
 queue_dirty_count INTEGER NOT NULL DEFAULT 0 CHECK(queue_dirty_count>=0),
 queue_ack_revision INTEGER NOT NULL DEFAULT 0 CHECK(queue_ack_revision>=0),
 queue_store_id TEXT,
 queue_retirement_pending INTEGER NOT NULL DEFAULT 0
 CHECK(queue_retirement_pending IN (0,1))
) WITHOUT ROWID;

CREATE TABLE analytics_change_limits (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1),
 max_dirty INTEGER NOT NULL CHECK(max_dirty>0),
 tracking_sha256 TEXT NOT NULL CHECK(length(tracking_sha256)=64),
 membership_nonce TEXT NOT NULL CHECK(length(membership_nonce)=32)
);

CREATE TABLE findings_selections (
 installation_id TEXT NOT NULL,
 creator_account_id TEXT NOT NULL,
 selection_version INTEGER NOT NULL CHECK(typeof(selection_version)='integer' AND selection_version BETWEEN 1 AND 9007199254740991),
 state TEXT NOT NULL CHECK(state IN ('selected','removed')),
 profile_sha256 TEXT,
 enrollment_id TEXT REFERENCES text_analysis_enrollments(enrollment_id),
 recovery_intent TEXT,
 selection_binding BLOB CHECK(selection_binding IS NULL OR
   (typeof(selection_binding)='blob' AND length(selection_binding) BETWEEN 1 AND 131072)),
 PRIMARY KEY(installation_id,creator_account_id),
 CHECK((state='removed' AND profile_sha256 IS NULL AND enrollment_id IS NULL AND selection_binding IS NULL)
    OR (state='selected' AND profile_sha256 IS NOT NULL AND (
        (enrollment_id IS NOT NULL AND recovery_intent IS NULL AND (selection_binding IS NULL OR length(selection_binding)<=65536))
     OR (enrollment_id IS NULL AND recovery_intent IS NOT NULL AND selection_binding IS NOT NULL))))
) WITHOUT ROWID;

CREATE TABLE analytics_dirty_scopes (
 creator_account_id TEXT NOT NULL,
 consumer TEXT NOT NULL CHECK(consumer IN ('findings','queue')),
 scope_kind TEXT NOT NULL CHECK(scope_kind IN ('account','conversation','message')),
 scope_key TEXT NOT NULL CHECK(scope_kind!='account' OR scope_key='*'),
 last_change_revision INTEGER NOT NULL CHECK(last_change_revision>0),
 change_flags INTEGER NOT NULL CHECK(change_flags>0),
 PRIMARY KEY(creator_account_id,consumer,scope_kind,scope_key)
) WITHOUT ROWID;

CREATE TABLE analytics_insert_notes (
 table_name TEXT PRIMARY KEY CHECK(table_name IN ('account_heads','account_chats','account_messages','entity_tombstones','deletion_barriers','findings_selections')),
 key_conflict INTEGER NOT NULL CHECK(key_conflict IN (0,1)),
 candidate_rowid INTEGER
) WITHOUT ROWID;

-- Also covers the original account/chat lookup by its leading columns.
DROP INDEX participant_deletion_chat_scopes_account_chat;
CREATE INDEX participant_deletion_chat_scopes_latest
 ON participant_deletion_chat_scopes(creator_account_id,chat_id,deleted_at DESC);

CREATE INDEX findings_selection_account_version
 ON findings_selections(creator_account_id,selection_version DESC,installation_id);

CREATE INDEX analytics_dirty_order ON analytics_dirty_scopes(creator_account_id,consumer,last_change_revision);

CREATE INDEX account_messages_queue_conversation ON account_messages(creator_account_id,chat_id,message_id);

CREATE INDEX analytics_inactive_queue_work ON analytics_change_heads(creator_account_id)
 WHERE queue_retirement_pending=1;

CREATE INDEX analytics_active_enrollment_account ON text_analysis_enrollments(creator_account_id,installation_id)
 WHERE state IN ('enabled','paused');

INSERT INTO analytics_change_limits VALUES(1,4096,'b15a6a006486274374461445bee64bc65b1a20890b5d2e487be42c044c403d32',lower(hex(randomblob(16))));
INSERT INTO analytics_insert_notes VALUES
 ('account_heads',0,NULL),('account_chats',0,NULL),('account_messages',0,NULL),
 ('entity_tombstones',0,NULL),('deletion_barriers',0,NULL),('findings_selections',0,NULL);

-- Starting from an existing account requires complete discovery by both consumers.
-- No saved view is inferred from an execution enrollment.
INSERT INTO analytics_change_heads(creator_account_id,change_revision,dirty_count,queue_revision,queue_dirty_count)
 SELECT creator_account_id,1,1,1,1 FROM account_heads;
INSERT INTO analytics_dirty_scopes
 SELECT creator_account_id,'findings','account','*',1,1 FROM account_heads
 UNION ALL SELECT creator_account_id,'queue','account','*',1,1 FROM account_heads;

-- Flags: source 1, contribution 2, selection 4, safety 8, reconstruction 16.

CREATE VIEW analytics_change_requests(creator_account_id,scope_kind,scope_key,change_flags,safety) AS
 SELECT NULL,NULL,NULL,NULL,NULL WHERE 0;

CREATE VIEW analytics_change_source_requests(creator_account_id,scope_kind,scope_key,change_flags,safety) AS
 SELECT NULL,NULL,NULL,NULL,NULL WHERE 0;

CREATE VIEW analytics_change_selection_order AS
 SELECT * FROM findings_selections ORDER BY selection_version DESC,installation_id;

CREATE TRIGGER analytics_change_contributions_insert AFTER INSERT ON knowledge_contributions
BEGIN
 INSERT INTO analytics_change_requests SELECT s.creator_account_id,'message',s.message_id,2,0
  FROM knowledge_sources AS s WHERE s.job_id=NEW.job_id;
END;

CREATE TRIGGER analytics_change_contributions_delete BEFORE DELETE ON knowledge_contributions
BEGIN
 INSERT INTO analytics_change_requests SELECT s.creator_account_id,'message',s.message_id,2,1
  FROM knowledge_sources AS s WHERE s.job_id=OLD.job_id;
END;

CREATE TRIGGER analytics_change_jobs_delete BEFORE DELETE ON knowledge_jobs
WHEN OLD.state IN ('committed','failed')
BEGIN
 INSERT INTO analytics_change_requests SELECT s.creator_account_id,'message',s.message_id,2,OLD.state='committed'
  FROM knowledge_sources AS s WHERE s.job_id=OLD.job_id;
END;

CREATE TRIGGER analytics_change_jobs_failed AFTER UPDATE OF state ON knowledge_jobs
WHEN NEW.state='failed' AND OLD.state IS NOT 'failed'
BEGIN
 INSERT INTO analytics_change_requests SELECT s.creator_account_id,'message',s.message_id,2,0
  FROM knowledge_sources AS s WHERE s.job_id=NEW.job_id;
END;

CREATE TRIGGER analytics_change_scope_added AFTER INSERT ON analytics_dirty_scopes
WHEN NEW.consumer='findings'
BEGIN
 UPDATE analytics_change_heads SET dirty_count=dirty_count+1 WHERE creator_account_id=NEW.creator_account_id;
END;

CREATE TRIGGER analytics_change_scope_removed AFTER DELETE ON analytics_dirty_scopes
WHEN OLD.consumer='findings'
BEGIN
 UPDATE analytics_change_heads SET dirty_count=dirty_count-1 WHERE creator_account_id=OLD.creator_account_id;
END;

CREATE TRIGGER analytics_change_collapse AFTER UPDATE OF dirty_count ON analytics_change_heads
WHEN NEW.dirty_count>OLD.dirty_count AND NEW.dirty_count>(
 SELECT max_dirty FROM analytics_change_limits WHERE singleton=1)
BEGIN
 UPDATE analytics_dirty_scopes SET scope_kind='account',scope_key='*'
  WHERE creator_account_id=NEW.creator_account_id AND consumer='findings'
   AND (scope_kind,scope_key)=(SELECT scope_kind,scope_key FROM analytics_dirty_scopes
    WHERE creator_account_id=NEW.creator_account_id AND consumer='findings'
    ORDER BY scope_kind,scope_key LIMIT 1);
 UPDATE analytics_dirty_scopes SET last_change_revision=NEW.change_revision,change_flags=(
  SELECT 16|max(change_flags&1)|max(change_flags&2)|max(change_flags&4)|max(change_flags&8)
  FROM analytics_dirty_scopes WHERE creator_account_id=NEW.creator_account_id AND consumer='findings')
  WHERE creator_account_id=NEW.creator_account_id AND consumer='findings' AND scope_kind='account';
 DELETE FROM analytics_dirty_scopes
  WHERE creator_account_id=NEW.creator_account_id AND consumer='findings' AND scope_kind<>'account';
END;

CREATE TRIGGER analytics_change_queue_scope_added AFTER INSERT ON analytics_dirty_scopes
WHEN NEW.consumer='queue'
BEGIN
 UPDATE analytics_change_heads SET queue_dirty_count=queue_dirty_count+1 WHERE creator_account_id=NEW.creator_account_id;
END;

CREATE TRIGGER analytics_change_queue_scope_removed AFTER DELETE ON analytics_dirty_scopes
WHEN OLD.consumer='queue'
BEGIN
 UPDATE analytics_change_heads SET queue_dirty_count=queue_dirty_count-1 WHERE creator_account_id=OLD.creator_account_id;
END;

CREATE TRIGGER analytics_change_queue_collapse AFTER UPDATE OF queue_dirty_count ON analytics_change_heads
WHEN NEW.queue_dirty_count>OLD.queue_dirty_count AND NEW.queue_dirty_count>(
 SELECT max_dirty FROM analytics_change_limits WHERE singleton=1)
BEGIN
 UPDATE analytics_dirty_scopes SET scope_kind='account',scope_key='*'
 WHERE creator_account_id=NEW.creator_account_id AND consumer='queue'
   AND NOT EXISTS(SELECT 1 FROM analytics_dirty_scopes WHERE creator_account_id=NEW.creator_account_id
                  AND consumer='queue' AND scope_kind='account' AND scope_key='*')
   AND (scope_kind,scope_key)=(SELECT scope_kind,scope_key FROM analytics_dirty_scopes
         WHERE creator_account_id=NEW.creator_account_id AND consumer='queue' ORDER BY scope_kind,scope_key LIMIT 1);
 UPDATE analytics_dirty_scopes SET last_change_revision=NEW.queue_revision,change_flags=(
   SELECT 16|max(change_flags&1)|max(change_flags&4)|max(change_flags&8)
   FROM analytics_dirty_scopes WHERE creator_account_id=NEW.creator_account_id AND consumer='queue')
 WHERE creator_account_id=NEW.creator_account_id AND consumer='queue' AND scope_kind='account';
 DELETE FROM analytics_dirty_scopes
  WHERE creator_account_id=NEW.creator_account_id AND consumer='queue' AND scope_kind<>'account';
END;

CREATE TRIGGER analytics_change_messages_insert AFTER INSERT ON account_messages
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(NEW.creator_account_id,'message',NEW.message_id,1,0);
END;

CREATE TRIGGER analytics_change_messages_update AFTER UPDATE ON account_messages
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.message_id IS NOT OLD.message_id
 OR NEW.chat_id IS NOT OLD.chat_id OR NEW.sender_platform_user_id IS NOT OLD.sender_platform_user_id
 OR NEW.text IS NOT OLD.text OR NEW.sent_at IS NOT OLD.sent_at OR NEW.direction IS NOT OLD.direction
 OR NEW.upstream_updated_at IS NOT OLD.upstream_updated_at OR NEW.content_hash IS NOT OLD.content_hash
 OR NEW.winning_stream_epoch IS NOT OLD.winning_stream_epoch OR NEW.winning_source_seq IS NOT OLD.winning_source_seq
 OR NEW.winning_event_id IS NOT OLD.winning_event_id OR NEW.is_deleted IS NOT OLD.is_deleted
 OR NEW.lifecycle_origin IS NOT OLD.lifecycle_origin OR NEW.lifecycle_started_at IS NOT OLD.lifecycle_started_at
 OR NEW.event_kind_json IS NOT OLD.event_kind_json
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(OLD.creator_account_id,'message',OLD.message_id,1,1);
 INSERT INTO analytics_change_source_requests SELECT NEW.creator_account_id,'message',NEW.message_id,1,1
  WHERE NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.message_id IS NOT OLD.message_id;
END;

CREATE TRIGGER analytics_change_messages_delete AFTER DELETE ON account_messages
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(OLD.creator_account_id,'message',OLD.message_id,1,1);
END;

CREATE TRIGGER analytics_change_chats_insert AFTER INSERT ON account_chats
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(NEW.creator_account_id,'conversation',NEW.chat_id,1,0);
END;

CREATE TRIGGER analytics_change_chats_update AFTER UPDATE ON account_chats
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.chat_id IS NOT OLD.chat_id
 OR NEW.platform_user_id IS NOT OLD.platform_user_id OR NEW.is_deleted IS NOT OLD.is_deleted
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(OLD.creator_account_id,'conversation',OLD.chat_id,1,1);
 INSERT INTO analytics_change_source_requests SELECT NEW.creator_account_id,'conversation',NEW.chat_id,1,1
  WHERE NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.chat_id IS NOT OLD.chat_id;
END;

CREATE TRIGGER analytics_change_chats_delete AFTER DELETE ON account_chats
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(OLD.creator_account_id,'conversation',OLD.chat_id,1,1);
END;

CREATE TRIGGER analytics_change_heads_insert AFTER INSERT ON account_heads
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(NEW.creator_account_id,'account','*',1,0);
END;

CREATE TRIGGER analytics_change_heads_update AFTER UPDATE OF creator_account_id ON account_heads
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(OLD.creator_account_id,'account','*',1,1);
 INSERT INTO analytics_change_source_requests VALUES(NEW.creator_account_id,'account','*',1,1);
END;

CREATE TRIGGER analytics_change_heads_delete AFTER DELETE ON account_heads
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(OLD.creator_account_id,'account','*',1,1);
END;

CREATE TRIGGER analytics_change_tombstones_insert AFTER INSERT ON entity_tombstones
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(NEW.creator_account_id,
  CASE NEW.entity_kind WHEN 'message' THEN 'message' ELSE 'conversation' END,NEW.entity_id,1,1);
END;

CREATE TRIGGER analytics_change_tombstones_update AFTER UPDATE ON entity_tombstones
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.entity_kind IS NOT OLD.entity_kind
 OR NEW.entity_id IS NOT OLD.entity_id
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(OLD.creator_account_id,
  CASE OLD.entity_kind WHEN 'message' THEN 'message' ELSE 'conversation' END,OLD.entity_id,1,1);
 INSERT INTO analytics_change_source_requests VALUES(NEW.creator_account_id,
  CASE NEW.entity_kind WHEN 'message' THEN 'message' ELSE 'conversation' END,NEW.entity_id,1,1);
END;

CREATE TRIGGER analytics_change_tombstones_delete AFTER DELETE ON entity_tombstones
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(OLD.creator_account_id,
  CASE OLD.entity_kind WHEN 'message' THEN 'message' ELSE 'conversation' END,OLD.entity_id,1,1);
END;

CREATE TRIGGER analytics_change_barriers_insert AFTER INSERT ON deletion_barriers
WHEN NEW.scope_kind<>'participant'
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(NEW.creator_account_id,
  CASE NEW.scope_kind WHEN 'message' THEN 'message' WHEN 'conversation' THEN 'conversation' ELSE 'account' END,
  CASE NEW.scope_kind WHEN 'account' THEN '*' ELSE NEW.scope_key END,1,1);
END;

CREATE TRIGGER analytics_change_barriers_participant_insert AFTER INSERT ON deletion_barriers
WHEN NEW.scope_kind='participant'
BEGIN
 INSERT INTO analytics_change_source_requests SELECT NEW.creator_account_id,'conversation',c.chat_id,1,1
  FROM account_chats AS c WHERE c.creator_account_id=NEW.creator_account_id AND c.platform_user_id=NEW.scope_key;
END;

CREATE TRIGGER analytics_change_barriers_update AFTER UPDATE ON deletion_barriers
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.scope_kind IS NOT OLD.scope_kind
 OR NEW.scope_key IS NOT OLD.scope_key OR NEW.deleted_at IS NOT OLD.deleted_at
BEGIN
 INSERT INTO analytics_change_source_requests SELECT b.account,
  CASE b.kind WHEN 'message' THEN 'message' WHEN 'conversation' THEN 'conversation' ELSE 'account' END,
  CASE b.kind WHEN 'account' THEN '*' ELSE b.key END,1,1
  FROM (SELECT OLD.creator_account_id AS account,OLD.scope_kind AS kind,OLD.scope_key AS key
        UNION SELECT NEW.creator_account_id,NEW.scope_kind,NEW.scope_key) AS b WHERE b.kind<>'participant';
 INSERT INTO analytics_change_source_requests SELECT c.creator_account_id,'conversation',c.chat_id,1,1
  FROM account_chats AS c
  JOIN (SELECT OLD.creator_account_id AS account,OLD.scope_kind AS kind,OLD.scope_key AS key
        UNION SELECT NEW.creator_account_id,NEW.scope_kind,NEW.scope_key) AS b
   ON c.creator_account_id=b.account AND c.platform_user_id=b.key WHERE b.kind='participant';
END;

CREATE TRIGGER analytics_change_barriers_delete AFTER DELETE ON deletion_barriers
BEGIN
 INSERT INTO analytics_change_source_requests SELECT OLD.creator_account_id,
  CASE OLD.scope_kind WHEN 'message' THEN 'message' WHEN 'conversation' THEN 'conversation' ELSE 'account' END,
  CASE OLD.scope_kind WHEN 'account' THEN '*' ELSE OLD.scope_key END,1,1 WHERE OLD.scope_kind<>'participant';
 INSERT INTO analytics_change_source_requests SELECT OLD.creator_account_id,'conversation',c.chat_id,1,1
  FROM account_chats AS c WHERE OLD.scope_kind='participant'
  AND c.creator_account_id=OLD.creator_account_id AND c.platform_user_id=OLD.scope_key;
END;

CREATE TRIGGER analytics_change_participant_scopes_insert AFTER INSERT ON participant_deletion_chat_scopes
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(NEW.creator_account_id,'conversation',NEW.chat_id,1,1);
END;

CREATE TRIGGER analytics_change_participant_scopes_delete AFTER DELETE ON participant_deletion_chat_scopes
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(OLD.creator_account_id,'conversation',OLD.chat_id,1,1);
END;

CREATE TRIGGER analytics_change_selection_update AFTER UPDATE ON findings_selections
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(OLD.creator_account_id,'account','*',4,1);
 INSERT INTO analytics_change_source_requests SELECT NEW.creator_account_id,'account','*',4,1
  WHERE NEW.creator_account_id IS NOT OLD.creator_account_id;
END;

CREATE TRIGGER analytics_change_selection_delete AFTER DELETE ON findings_selections
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(OLD.creator_account_id,'account','*',4,1);
END;

-- Pause and resume change admission only. Readers check the live mode.
CREATE TRIGGER analytics_change_enrollment_state AFTER UPDATE OF state ON text_analysis_enrollments
WHEN NEW.state='retired'
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(NEW.creator_account_id,'account','*',4,1);
END;

CREATE TRIGGER analytics_change_heads_no_displacing_insert
BEFORE INSERT ON analytics_change_heads
WHEN EXISTS(SELECT 1 FROM analytics_change_heads WHERE creator_account_id=NEW.creator_account_id)
BEGIN
 SELECT RAISE(ABORT,'analytics_change_head_conflict');
END;

CREATE TRIGGER analytics_change_heads_key_immutable
BEFORE UPDATE OF creator_account_id ON analytics_change_heads
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id
BEGIN
 SELECT RAISE(ABORT,'analytics_change_head_conflict');
END;

CREATE TRIGGER analytics_change_scopes_no_displacing_insert
BEFORE INSERT ON analytics_dirty_scopes
WHEN EXISTS(SELECT 1 FROM analytics_dirty_scopes WHERE creator_account_id=NEW.creator_account_id
 AND consumer=NEW.consumer AND scope_kind=NEW.scope_kind AND scope_key=NEW.scope_key)
BEGIN
 SELECT RAISE(ABORT,'analytics_change_scope_conflict');
END;

CREATE TRIGGER analytics_change_scopes_no_displacing_update
BEFORE UPDATE OF creator_account_id,consumer,scope_kind,scope_key ON analytics_dirty_scopes
WHEN (NEW.creator_account_id,NEW.consumer) IS NOT (OLD.creator_account_id,OLD.consumer)
 OR ((NEW.scope_kind,NEW.scope_key) IS NOT (OLD.scope_kind,OLD.scope_key) AND EXISTS(
 SELECT 1 FROM analytics_dirty_scopes WHERE creator_account_id=NEW.creator_account_id
 AND consumer=NEW.consumer AND scope_kind=NEW.scope_kind AND scope_key=NEW.scope_key))
BEGIN
 SELECT RAISE(ABORT,'analytics_change_scope_conflict');
END;

CREATE TRIGGER analytics_change_record INSTEAD OF INSERT ON analytics_change_requests
BEGIN
 INSERT INTO analytics_change_heads(creator_account_id) SELECT NEW.creator_account_id
 WHERE NOT EXISTS(SELECT 1 FROM analytics_change_heads WHERE creator_account_id=NEW.creator_account_id);
 UPDATE analytics_change_heads SET change_revision=change_revision+1,
  safety_revision=safety_revision+(NEW.safety<>0),
  contribution_revision=contribution_revision+((NEW.change_flags&2)<>0)
  WHERE creator_account_id=NEW.creator_account_id;
 UPDATE analytics_dirty_scopes SET
  last_change_revision=(SELECT change_revision FROM analytics_change_heads WHERE creator_account_id=NEW.creator_account_id),
  change_flags=change_flags|NEW.change_flags|(CASE WHEN NEW.safety<>0 THEN 8 ELSE 0 END)
  WHERE creator_account_id=NEW.creator_account_id AND consumer='findings'
   AND (scope_kind,scope_key) IN (SELECT
    CASE WHEN a.scope_key IS NULL THEN NEW.scope_kind ELSE 'account' END,
    CASE WHEN a.scope_key IS NULL THEN NEW.scope_key ELSE '*' END
    FROM (SELECT 1) LEFT JOIN analytics_dirty_scopes AS a
      ON a.creator_account_id=NEW.creator_account_id AND a.consumer='findings'
      AND a.scope_kind='account' AND a.scope_key='*');
 INSERT INTO analytics_dirty_scopes
  SELECT NEW.creator_account_id,'findings',NEW.scope_kind,NEW.scope_key,change_revision,
   NEW.change_flags|(CASE WHEN NEW.safety<>0 THEN 8 ELSE 0 END)
  FROM analytics_change_heads WHERE creator_account_id=NEW.creator_account_id AND changes()=0;
END;

CREATE TRIGGER analytics_change_queue_record INSTEAD OF INSERT ON analytics_change_source_requests
BEGIN
 INSERT INTO analytics_change_requests VALUES(NEW.creator_account_id,NEW.scope_kind,NEW.scope_key,NEW.change_flags,NEW.safety);
 UPDATE analytics_change_heads SET queue_revision=change_revision,queue_retirement_pending=CASE
  WHEN (queue_store_id IS NOT NULL OR findings_store_id IS NOT NULL OR (NEW.change_flags&4)<>0 OR queue_retirement_pending=1)
   AND NOT EXISTS(SELECT 1 FROM text_analysis_enrollments WHERE creator_account_id=NEW.creator_account_id
    AND state IN ('enabled','paused')
    AND installation_id=coalesce((SELECT installation_id FROM authoritative_pair WHERE singleton=1),installation_id))
  THEN 1 ELSE 0 END WHERE creator_account_id=NEW.creator_account_id;
 UPDATE analytics_dirty_scopes SET
  last_change_revision=(SELECT queue_revision FROM analytics_change_heads WHERE creator_account_id=NEW.creator_account_id),
  change_flags=change_flags|NEW.change_flags|(CASE WHEN NEW.safety<>0 THEN 8 ELSE 0 END)
  WHERE creator_account_id=NEW.creator_account_id AND consumer='queue'
   AND scope_kind=NEW.scope_kind AND scope_key=NEW.scope_key;
 INSERT INTO analytics_dirty_scopes
  SELECT NEW.creator_account_id,'queue',NEW.scope_kind,NEW.scope_key,queue_revision,
   NEW.change_flags|(CASE WHEN NEW.safety<>0 THEN 8 ELSE 0 END)
  FROM analytics_change_heads WHERE creator_account_id=NEW.creator_account_id AND changes()=0;
END;

CREATE TRIGGER analytics_change_selection_insert AFTER INSERT ON findings_selections
BEGIN
 INSERT INTO analytics_change_source_requests
 SELECT NEW.creator_account_id,'account','*',4,
  NOT EXISTS(SELECT 1 FROM authoritative_pair WHERE singleton=1)
  AND NEW.installation_id=(SELECT installation_id FROM analytics_change_selection_order
   WHERE creator_account_id=NEW.creator_account_id LIMIT 1)
  AND EXISTS(SELECT 1 FROM analytics_change_selection_order WHERE creator_account_id=NEW.creator_account_id LIMIT 1 OFFSET 1);
END;

CREATE TRIGGER analytics_change_terminal_reason AFTER UPDATE OF terminal_reason ON text_analysis_intents
WHEN NEW.terminal_reason IS NOT OLD.terminal_reason AND NEW.authority_kind='license'
 AND EXISTS(SELECT 1 FROM knowledge_jobs WHERE job_id=NEW.job_id AND state='failed')
BEGIN
 INSERT INTO analytics_change_requests
 SELECT creator_account_id,'message',message_id,2,0 FROM knowledge_sources WHERE job_id=NEW.job_id;
END;

CREATE TRIGGER analytics_change_account_heads_note BEFORE INSERT ON account_heads
BEGIN
 UPDATE analytics_insert_notes SET key_conflict=EXISTS(
  SELECT 1 FROM account_heads WHERE creator_account_id=NEW.creator_account_id),
  candidate_rowid=(SELECT rowid FROM account_heads WHERE rowid=NEW.rowid)
 WHERE table_name='account_heads';
END;

CREATE TRIGGER analytics_change_account_heads_check AFTER INSERT ON account_heads
WHEN coalesce((SELECT key_conflict OR candidate_rowid IS NEW.rowid FROM analytics_insert_notes
 WHERE table_name='account_heads'),1)
BEGIN
 SELECT RAISE(ABORT,'source_displacing_insert');
END;

CREATE TRIGGER analytics_change_account_heads_move BEFORE UPDATE OF creator_account_id,rowid,_rowid_,oid ON account_heads
WHEN (NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.rowid IS NOT OLD.rowid)
 AND (EXISTS(SELECT 1 FROM account_heads WHERE creator_account_id=NEW.creator_account_id AND rowid<>OLD.rowid)
  OR (NEW.rowid<>OLD.rowid AND EXISTS(SELECT 1 FROM account_heads WHERE rowid=NEW.rowid)))
BEGIN
 SELECT RAISE(ABORT,'source_displacing_update');
END;

CREATE TRIGGER analytics_change_account_chats_note BEFORE INSERT ON account_chats
BEGIN
 UPDATE analytics_insert_notes SET key_conflict=EXISTS(
  SELECT 1 FROM account_chats WHERE creator_account_id=NEW.creator_account_id AND chat_id=NEW.chat_id),
  candidate_rowid=(SELECT rowid FROM account_chats WHERE rowid=NEW.rowid)
 WHERE table_name='account_chats';
END;

CREATE TRIGGER analytics_change_account_chats_check AFTER INSERT ON account_chats
WHEN coalesce((SELECT key_conflict OR candidate_rowid IS NEW.rowid FROM analytics_insert_notes
 WHERE table_name='account_chats'),1)
BEGIN
 SELECT RAISE(ABORT,'source_displacing_insert');
END;

CREATE TRIGGER analytics_change_account_chats_move BEFORE UPDATE OF creator_account_id,chat_id,rowid,_rowid_,oid ON account_chats
WHEN (NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.chat_id IS NOT OLD.chat_id OR NEW.rowid IS NOT OLD.rowid)
 AND (EXISTS(SELECT 1 FROM account_chats WHERE creator_account_id=NEW.creator_account_id AND chat_id=NEW.chat_id AND rowid<>OLD.rowid)
  OR (NEW.rowid<>OLD.rowid AND EXISTS(SELECT 1 FROM account_chats WHERE rowid=NEW.rowid)))
BEGIN
 SELECT RAISE(ABORT,'source_displacing_update');
END;

CREATE TRIGGER analytics_change_account_messages_note BEFORE INSERT ON account_messages
BEGIN
 UPDATE analytics_insert_notes SET key_conflict=EXISTS(
  SELECT 1 FROM account_messages WHERE creator_account_id=NEW.creator_account_id AND message_id=NEW.message_id),
  candidate_rowid=(SELECT rowid FROM account_messages WHERE rowid=NEW.rowid)
 WHERE table_name='account_messages';
END;

CREATE TRIGGER analytics_change_account_messages_check AFTER INSERT ON account_messages
WHEN coalesce((SELECT key_conflict OR candidate_rowid IS NEW.rowid FROM analytics_insert_notes
 WHERE table_name='account_messages'),1)
BEGIN
 SELECT RAISE(ABORT,'source_displacing_insert');
END;

CREATE TRIGGER analytics_change_account_messages_move BEFORE UPDATE OF creator_account_id,message_id,rowid,_rowid_,oid ON account_messages
WHEN (NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.message_id IS NOT OLD.message_id OR NEW.rowid IS NOT OLD.rowid)
 AND (EXISTS(SELECT 1 FROM account_messages WHERE creator_account_id=NEW.creator_account_id AND message_id=NEW.message_id AND rowid<>OLD.rowid)
  OR (NEW.rowid<>OLD.rowid AND EXISTS(SELECT 1 FROM account_messages WHERE rowid=NEW.rowid)))
BEGIN
 SELECT RAISE(ABORT,'source_displacing_update');
END;

CREATE TRIGGER analytics_change_entity_tombstones_note BEFORE INSERT ON entity_tombstones
BEGIN
 UPDATE analytics_insert_notes SET key_conflict=EXISTS(
  SELECT 1 FROM entity_tombstones WHERE creator_account_id=NEW.creator_account_id AND entity_kind=NEW.entity_kind AND entity_id=NEW.entity_id),
  candidate_rowid=(SELECT rowid FROM entity_tombstones WHERE rowid=NEW.rowid)
 WHERE table_name='entity_tombstones';
END;

CREATE TRIGGER analytics_change_entity_tombstones_check AFTER INSERT ON entity_tombstones
WHEN coalesce((SELECT key_conflict OR candidate_rowid IS NEW.rowid FROM analytics_insert_notes
 WHERE table_name='entity_tombstones'),1)
BEGIN
 SELECT RAISE(ABORT,'source_displacing_insert');
END;

CREATE TRIGGER analytics_change_entity_tombstones_move BEFORE UPDATE OF creator_account_id,entity_kind,entity_id,rowid,_rowid_,oid ON entity_tombstones
WHEN (NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.entity_kind IS NOT OLD.entity_kind OR NEW.entity_id IS NOT OLD.entity_id OR NEW.rowid IS NOT OLD.rowid)
 AND (EXISTS(SELECT 1 FROM entity_tombstones WHERE creator_account_id=NEW.creator_account_id AND entity_kind=NEW.entity_kind AND entity_id=NEW.entity_id AND rowid<>OLD.rowid)
  OR (NEW.rowid<>OLD.rowid AND EXISTS(SELECT 1 FROM entity_tombstones WHERE rowid=NEW.rowid)))
BEGIN
 SELECT RAISE(ABORT,'source_displacing_update');
END;

CREATE TRIGGER analytics_change_deletion_barriers_note BEFORE INSERT ON deletion_barriers
BEGIN
 UPDATE analytics_insert_notes SET key_conflict=EXISTS(
  SELECT 1 FROM deletion_barriers WHERE creator_account_id=NEW.creator_account_id AND scope_kind=NEW.scope_kind AND scope_key=NEW.scope_key),
  candidate_rowid=(SELECT rowid FROM deletion_barriers WHERE rowid=NEW.rowid)
 WHERE table_name='deletion_barriers';
END;

CREATE TRIGGER analytics_change_deletion_barriers_check AFTER INSERT ON deletion_barriers
WHEN coalesce((SELECT key_conflict OR candidate_rowid IS NEW.rowid FROM analytics_insert_notes
 WHERE table_name='deletion_barriers'),1)
BEGIN
 SELECT RAISE(ABORT,'source_displacing_insert');
END;

CREATE TRIGGER analytics_change_deletion_barriers_move BEFORE UPDATE OF creator_account_id,scope_kind,scope_key,rowid,_rowid_,oid ON deletion_barriers
WHEN (NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.scope_kind IS NOT OLD.scope_kind OR NEW.scope_key IS NOT OLD.scope_key OR NEW.rowid IS NOT OLD.rowid)
 AND (EXISTS(SELECT 1 FROM deletion_barriers WHERE creator_account_id=NEW.creator_account_id AND scope_kind=NEW.scope_kind AND scope_key=NEW.scope_key AND rowid<>OLD.rowid)
  OR (NEW.rowid<>OLD.rowid AND EXISTS(SELECT 1 FROM deletion_barriers WHERE rowid=NEW.rowid)))
BEGIN
 SELECT RAISE(ABORT,'source_displacing_update');
END;

CREATE TRIGGER analytics_change_findings_selections_note BEFORE INSERT ON findings_selections
BEGIN
 UPDATE analytics_insert_notes SET key_conflict=EXISTS(
  SELECT 1 FROM findings_selections WHERE installation_id=NEW.installation_id AND creator_account_id=NEW.creator_account_id)
 WHERE table_name='findings_selections';
END;

CREATE TRIGGER analytics_change_findings_selections_check AFTER INSERT ON findings_selections
WHEN coalesce((SELECT key_conflict FROM analytics_insert_notes
 WHERE table_name='findings_selections'),1)
BEGIN
 SELECT RAISE(ABORT,'source_displacing_insert');
END;

CREATE TRIGGER analytics_change_findings_selections_move BEFORE UPDATE OF installation_id,creator_account_id ON findings_selections
WHEN (NEW.installation_id IS NOT OLD.installation_id OR NEW.creator_account_id IS NOT OLD.creator_account_id)
 AND (EXISTS(SELECT 1 FROM findings_selections WHERE installation_id=NEW.installation_id AND creator_account_id=NEW.creator_account_id))
BEGIN
 SELECT RAISE(ABORT,'source_displacing_update');
END;

CREATE TRIGGER analytics_change_contributions_no_displacing_insert BEFORE INSERT ON knowledge_contributions
WHEN EXISTS(SELECT 1 FROM knowledge_contributions WHERE job_id=NEW.job_id)
 OR EXISTS(SELECT 1 FROM knowledge_contributions WHERE contribution_id=NEW.contribution_id)
BEGIN
 SELECT RAISE(ABORT,'source_displacing_insert');
END;

CREATE TRIGGER analytics_change_participant_scopes_update AFTER UPDATE ON participant_deletion_chat_scopes
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.chat_id IS NOT OLD.chat_id
 OR NEW.participant_scope_key IS NOT OLD.participant_scope_key OR NEW.deleted_at IS NOT OLD.deleted_at
BEGIN
 INSERT INTO analytics_change_source_requests VALUES(OLD.creator_account_id,'conversation',OLD.chat_id,1,1);
 INSERT INTO analytics_change_source_requests VALUES(NEW.creator_account_id,'conversation',NEW.chat_id,1,1);
END;

CREATE TRIGGER analytics_change_canonical_membership_insert
AFTER INSERT ON account_heads
BEGIN
 UPDATE analytics_change_limits SET membership_nonce=lower(hex(randomblob(16))) WHERE singleton=1;
END;

CREATE TRIGGER analytics_change_canonical_membership_move
AFTER UPDATE OF creator_account_id ON account_heads
WHEN OLD.creator_account_id IS NOT NEW.creator_account_id
BEGIN
 UPDATE analytics_change_limits SET membership_nonce=lower(hex(randomblob(16))) WHERE singleton=1;
END;

CREATE TRIGGER analytics_change_tracked_membership_insert
AFTER INSERT ON analytics_change_heads
BEGIN
 UPDATE analytics_change_limits SET membership_nonce=lower(hex(randomblob(16))) WHERE singleton=1;
END;

-- Saved choices and their optional catalogues use the canonical storage budget.
CREATE TRIGGER canonical_capacity_findings_selections_insert AFTER INSERT ON findings_selections
BEGIN
 INSERT INTO canonical_capacity_delta VALUES ('storage_units',
   length(NEW.installation_id)+length(NEW.creator_account_id)+8+length(NEW.state)
   +coalesce(length(NEW.profile_sha256),0)+coalesce(length(NEW.enrollment_id),0)
   +coalesce(length(NEW.recovery_intent),0)+coalesce(length(NEW.selection_binding),0));
END;
CREATE TRIGGER canonical_capacity_findings_selections_delete AFTER DELETE ON findings_selections
BEGIN
 INSERT INTO canonical_capacity_delta VALUES ('storage_units',
   -(length(OLD.installation_id)+length(OLD.creator_account_id)+8+length(OLD.state)
   +coalesce(length(OLD.profile_sha256),0)+coalesce(length(OLD.enrollment_id),0)
   +coalesce(length(OLD.recovery_intent),0)+coalesce(length(OLD.selection_binding),0)));
END;
CREATE TRIGGER canonical_capacity_findings_selections_update AFTER UPDATE ON findings_selections
BEGIN
 INSERT INTO canonical_capacity_delta VALUES ('storage_units',
   length(NEW.installation_id)+length(NEW.creator_account_id)+8+length(NEW.state)
   +coalesce(length(NEW.profile_sha256),0)+coalesce(length(NEW.enrollment_id),0)
   +coalesce(length(NEW.recovery_intent),0)+coalesce(length(NEW.selection_binding),0)
   -(length(OLD.installation_id)+length(OLD.creator_account_id)+8+length(OLD.state)
   +coalesce(length(OLD.profile_sha256),0)+coalesce(length(OLD.enrollment_id),0)
   +coalesce(length(OLD.recovery_intent),0)+coalesce(length(OLD.selection_binding),0)));
END;
