CREATE INDEX deletion_barriers_work_time ON deletion_barriers(creator_account_id,deleted_at);

DROP TRIGGER knowledge_result_barrier_insert;
DROP TRIGGER knowledge_result_barrier_update;

CREATE TRIGGER knowledge_result_barrier_insert AFTER INSERT ON deletion_barriers WHEN NEW.scope_kind='message'
BEGIN
 INSERT INTO knowledge_retiring
 SELECT DISTINCT r.job_id FROM knowledge_result_locations r
 JOIN account_messages m USING(creator_account_id,message_id)
 WHERE r.creator_account_id=NEW.creator_account_id AND r.message_id=NEW.scope_key
  AND (m.lifecycle_origin!='creator_import' OR m.lifecycle_started_at IS NULL OR NEW.deleted_at>=m.lifecycle_started_at);
END;

CREATE TRIGGER knowledge_result_barrier_update
AFTER UPDATE OF creator_account_id,scope_kind,scope_key,deleted_at ON deletion_barriers WHEN NEW.scope_kind='message'
BEGIN
 INSERT INTO knowledge_retiring
 SELECT DISTINCT r.job_id FROM knowledge_result_locations r
 JOIN account_messages m USING(creator_account_id,message_id)
 WHERE r.creator_account_id=NEW.creator_account_id AND r.message_id=NEW.scope_key
  AND (m.lifecycle_origin!='creator_import' OR m.lifecycle_started_at IS NULL OR NEW.deleted_at>=m.lifecycle_started_at);
END;

CREATE TRIGGER knowledge_result_barrier_wide_insert
AFTER INSERT ON deletion_barriers WHEN NEW.scope_kind IN ('account','conversation')
BEGIN
 INSERT INTO knowledge_retiring SELECT DISTINCT job_id FROM knowledge_result_barriers
 WHERE creator_account_id=NEW.creator_account_id AND kind=NEW.scope_kind AND key=NEW.scope_key
  AND (lifecycle_origin!='creator_import' OR lifecycle_started_at IS NULL OR NEW.deleted_at>=lifecycle_started_at);
END;

CREATE TRIGGER knowledge_result_barrier_wide_update
AFTER UPDATE OF creator_account_id,scope_kind,scope_key,deleted_at ON deletion_barriers
WHEN NEW.scope_kind IN ('account','conversation')
BEGIN
 INSERT INTO knowledge_retiring SELECT DISTINCT job_id FROM knowledge_result_barriers
 WHERE creator_account_id=NEW.creator_account_id AND kind=NEW.scope_kind AND key=NEW.scope_key
  AND (lifecycle_origin!='creator_import' OR lifecycle_started_at IS NULL OR NEW.deleted_at>=lifecycle_started_at);
END;
