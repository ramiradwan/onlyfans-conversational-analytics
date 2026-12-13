-- Keep the existing job deletion cascade as the sole retirement operation.
-- A newly inserted source can replace a live row without firing its delete trigger.
CREATE INDEX knowledge_sources_chat ON knowledge_sources(creator_account_id,conversation_id);

CREATE TRIGGER knowledge_message_insert AFTER INSERT ON account_messages
BEGIN
 DELETE FROM knowledge_jobs WHERE job_id IN (
  SELECT job_id FROM knowledge_sources WHERE creator_account_id=NEW.creator_account_id AND message_id=NEW.message_id);
END;

DROP TRIGGER knowledge_source_change;
CREATE TRIGGER knowledge_source_change BEFORE UPDATE ON account_messages
WHEN NEW.text IS NOT OLD.text OR NEW.sent_at IS NOT OLD.sent_at OR NEW.direction IS NOT OLD.direction
 OR NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.message_id IS NOT OLD.message_id
 OR NEW.sender_platform_user_id IS NOT OLD.sender_platform_user_id
 OR NEW.chat_id IS NOT OLD.chat_id OR NEW.is_deleted IS NOT OLD.is_deleted
 OR NEW.upstream_updated_at IS NOT OLD.upstream_updated_at OR NEW.content_hash IS NOT OLD.content_hash
 OR NEW.winning_stream_epoch IS NOT OLD.winning_stream_epoch OR NEW.winning_source_seq IS NOT OLD.winning_source_seq
 OR NEW.lifecycle_origin IS NOT OLD.lifecycle_origin OR NEW.lifecycle_started_at IS NOT OLD.lifecycle_started_at
 OR NEW.event_kind_json IS NOT OLD.event_kind_json
BEGIN
 DELETE FROM knowledge_jobs WHERE job_id IN (
  SELECT job_id FROM knowledge_sources WHERE creator_account_id=OLD.creator_account_id AND message_id=OLD.message_id);
END;

CREATE TRIGGER knowledge_chat_insert AFTER INSERT ON account_chats
BEGIN
 DELETE FROM knowledge_jobs WHERE job_id IN (
  SELECT job_id FROM knowledge_sources WHERE creator_account_id=NEW.creator_account_id AND conversation_id=NEW.chat_id);
END;

DROP TRIGGER knowledge_chat_change;
CREATE TRIGGER knowledge_chat_change BEFORE UPDATE ON account_chats
WHEN NEW.is_deleted IS NOT OLD.is_deleted OR NEW.platform_user_id IS NOT OLD.platform_user_id
 OR NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.chat_id IS NOT OLD.chat_id
BEGIN
 DELETE FROM knowledge_jobs WHERE job_id IN (
  SELECT job_id FROM knowledge_sources WHERE creator_account_id=OLD.creator_account_id AND conversation_id=OLD.chat_id);
END;

CREATE TRIGGER knowledge_account_delete BEFORE DELETE ON account_heads
BEGIN
 DELETE FROM knowledge_jobs WHERE creator_account_id=OLD.creator_account_id;
END;

CREATE TRIGGER knowledge_account_identity BEFORE UPDATE OF creator_account_id ON account_heads
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id
BEGIN
 DELETE FROM knowledge_jobs WHERE creator_account_id=OLD.creator_account_id;
END;

CREATE TRIGGER knowledge_account_insert AFTER INSERT ON account_heads
BEGIN
 DELETE FROM knowledge_jobs WHERE job_id IN (
  SELECT job_id FROM knowledge_sources WHERE creator_account_id=NEW.creator_account_id);
END;

CREATE TRIGGER knowledge_tombstone_insert AFTER INSERT ON entity_tombstones
BEGIN
 DELETE FROM knowledge_jobs WHERE job_id IN (
  SELECT job_id FROM knowledge_sources WHERE NEW.entity_kind='message'
   AND creator_account_id=NEW.creator_account_id AND message_id=NEW.entity_id
  UNION ALL
  SELECT job_id FROM knowledge_sources WHERE NEW.entity_kind='chat'
   AND creator_account_id=NEW.creator_account_id AND conversation_id=NEW.entity_id);
END;

CREATE TRIGGER knowledge_tombstone_update AFTER UPDATE OF creator_account_id,entity_kind,entity_id ON entity_tombstones
BEGIN
 DELETE FROM knowledge_jobs WHERE job_id IN (
  SELECT job_id FROM knowledge_sources WHERE NEW.entity_kind='message'
   AND creator_account_id=NEW.creator_account_id AND message_id=NEW.entity_id
  UNION ALL
  SELECT job_id FROM knowledge_sources WHERE NEW.entity_kind='chat'
   AND creator_account_id=NEW.creator_account_id AND conversation_id=NEW.entity_id);
END;

-- A barrier upsert can override the nested INSERT OR REPLACE policy. Refresh
-- only mappings this deletion will reinsert. Keep those for absent chats.
DROP TRIGGER deletion_barrier_capture_participant_chats_update;
CREATE TRIGGER deletion_barrier_capture_participant_chats_update
AFTER UPDATE OF creator_account_id,scope_kind,scope_key,deletion_revision,deleted_at ON deletion_barriers
WHEN NEW.scope_kind='participant'
BEGIN
 DELETE FROM participant_deletion_chat_scopes
 WHERE creator_account_id=NEW.creator_account_id AND participant_scope_key=NEW.scope_key
  AND chat_id IN (SELECT chat_id FROM account_chats
   WHERE creator_account_id=NEW.creator_account_id AND platform_user_id=NEW.scope_key);
 INSERT INTO participant_deletion_chat_scopes(
  creator_account_id,participant_scope_key,chat_id,deletion_revision,deleted_at)
 SELECT NEW.creator_account_id,NEW.scope_key,chat_id,NEW.deletion_revision,NEW.deleted_at
 FROM account_chats WHERE creator_account_id=NEW.creator_account_id AND platform_user_id=NEW.scope_key;
END;

-- Insertion already scrubs the mapped chat and messages in migration 0007.
CREATE TRIGGER knowledge_participant_scope AFTER UPDATE OF creator_account_id,chat_id,deleted_at
ON participant_deletion_chat_scopes
BEGIN
 DELETE FROM knowledge_jobs WHERE job_id IN (
  SELECT s.job_id FROM knowledge_sources s JOIN account_messages m USING(creator_account_id,message_id)
  WHERE s.creator_account_id=NEW.creator_account_id AND s.conversation_id=NEW.chat_id
   AND (m.lifecycle_origin!='creator_import' OR m.lifecycle_started_at IS NULL OR NEW.deleted_at>=m.lifecycle_started_at));
END;

-- Scope lookups use the message or conversation index. Participant barriers
-- already capture and scrub the matching chats in migration 0007.
CREATE VIEW knowledge_barrier_jobs AS
SELECT s.*,m.lifecycle_origin,m.lifecycle_started_at FROM (
 SELECT job_id,creator_account_id,message_id,'message' AS scope_kind,message_id AS scope_key FROM knowledge_sources
 UNION ALL
 SELECT job_id,creator_account_id,message_id,'conversation',conversation_id FROM knowledge_sources
 UNION ALL
 SELECT job_id,creator_account_id,message_id,'account','*' FROM knowledge_sources
) AS s JOIN account_messages m USING(creator_account_id,message_id);

CREATE TRIGGER knowledge_barrier_insert AFTER INSERT ON deletion_barriers
WHEN NEW.scope_kind!='participant'
BEGIN
 DELETE FROM knowledge_jobs WHERE job_id IN (
  SELECT job_id FROM knowledge_barrier_jobs
  WHERE creator_account_id=NEW.creator_account_id AND scope_kind=NEW.scope_kind AND scope_key=NEW.scope_key
   AND (lifecycle_origin!='creator_import' OR lifecycle_started_at IS NULL OR NEW.deleted_at>=lifecycle_started_at));
END;

CREATE TRIGGER knowledge_barrier_update AFTER UPDATE OF creator_account_id,scope_kind,scope_key,deleted_at ON deletion_barriers
WHEN NEW.scope_kind!='participant'
BEGIN
 DELETE FROM knowledge_jobs WHERE job_id IN (
  SELECT job_id FROM knowledge_barrier_jobs
  WHERE creator_account_id=NEW.creator_account_id AND scope_kind=NEW.scope_kind AND scope_key=NEW.scope_key
   AND (lifecycle_origin!='creator_import' OR lifecycle_started_at IS NULL OR NEW.deleted_at>=lifecycle_started_at));
END;
