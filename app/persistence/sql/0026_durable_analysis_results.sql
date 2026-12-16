CREATE TABLE knowledge_result_profiles (
 digest TEXT PRIMARY KEY CHECK(length(digest)=64 AND digest NOT GLOB '*[^0-9a-f]*'),
 document BLOB NOT NULL CHECK(typeof(document)='blob' AND length(document) BETWEEN 1 AND 1048576)
) WITHOUT ROWID;

CREATE TABLE knowledge_seals (
 job_id TEXT PRIMARY KEY CHECK(length(job_id)=36),
 contribution_id TEXT NOT NULL UNIQUE CHECK(length(contribution_id)=36),
 installation_id TEXT NOT NULL,
 organization_id TEXT NOT NULL,
 creator_account_id TEXT NOT NULL,
 account_ref TEXT NOT NULL,
 spec_sha256 TEXT NOT NULL CHECK(length(spec_sha256)=64 AND spec_sha256 NOT GLOB '*[^0-9a-f]*'),
 spec_z BLOB NOT NULL CHECK(typeof(spec_z)='blob' AND length(spec_z) BETWEEN 1 AND 17408),
 profile_sha256 TEXT NOT NULL REFERENCES knowledge_result_profiles(digest) ON DELETE RESTRICT,
 authorization_epoch INTEGER NOT NULL CHECK(typeof(authorization_epoch)='integer' AND authorization_epoch>=0),
 sealing_attempt_fence INTEGER NOT NULL CHECK(typeof(sealing_attempt_fence)='integer' AND sealing_attempt_fence>0),
 sealing_job_attempt_id TEXT NOT NULL CHECK(length(sealing_job_attempt_id)=36),
 member_count INTEGER NOT NULL CHECK(typeof(member_count)='integer' AND member_count BETWEEN 0 AND 100000),
 source_valid_until REAL CHECK(source_valid_until IS NULL OR
  (typeof(source_valid_until)='real' AND abs(source_valid_until)<=1.7976931348623157e308)),
 created_at REAL NOT NULL CHECK(typeof(created_at)='real'),
 sealed_at REAL NOT NULL CHECK(typeof(sealed_at)='real'),
 manifest_sha256 TEXT NOT NULL CHECK(length(manifest_sha256)=64 AND manifest_sha256 NOT GLOB '*[^0-9a-f]*'),
 seal_sha256 TEXT NOT NULL CHECK(length(seal_sha256)=64 AND seal_sha256 NOT GLOB '*[^0-9a-f]*'),
 CHECK((member_count=0)=(source_valid_until IS NULL)),
 UNIQUE(installation_id,job_id)
) WITHOUT ROWID;
CREATE INDEX knowledge_seals_owner ON knowledge_seals(creator_account_id,installation_id,organization_id,contribution_id);
CREATE INDEX knowledge_seals_profile ON knowledge_seals(profile_sha256);
CREATE INDEX knowledge_seals_due ON knowledge_seals(source_valid_until,job_id);
CREATE INDEX knowledge_seals_account_due ON knowledge_seals(creator_account_id,source_valid_until,job_id);

CREATE TABLE knowledge_results (
 job_id TEXT NOT NULL REFERENCES knowledge_seals(job_id) ON DELETE CASCADE,
 ordinal INTEGER NOT NULL CHECK(typeof(ordinal)='integer' AND ordinal BETWEEN 0 AND 99999),
 creator_account_id TEXT NOT NULL,
 conversation_id TEXT NOT NULL,
 message_id TEXT NOT NULL,
 participant_id TEXT NOT NULL,
 source_ref TEXT NOT NULL,
 source_version TEXT NOT NULL CHECK(length(source_version)=64 AND source_version NOT GLOB '*[^0-9a-f]*'),
 source_revision INTEGER NOT NULL CHECK(typeof(source_revision)='integer' AND source_revision>=0),
 text_sha256 TEXT NOT NULL CHECK(length(text_sha256)=64 AND text_sha256 NOT GLOB '*[^0-9a-f]*'),
 source_member_sha256 TEXT NOT NULL CHECK(length(source_member_sha256)=64 AND source_member_sha256 NOT GLOB '*[^0-9a-f]*'),
 record_sha256 TEXT NOT NULL CHECK(length(record_sha256)=64 AND record_sha256 NOT GLOB '*[^0-9a-f]*'),
 producing_attempt_fence INTEGER NOT NULL CHECK(typeof(producing_attempt_fence)='integer' AND producing_attempt_fence>0),
 producing_job_attempt_id TEXT NOT NULL CHECK(length(producing_job_attempt_id)=36),
 payload BLOB NOT NULL CHECK(typeof(payload)='blob' AND length(payload) BETWEEN 1 AND 65536),
 PRIMARY KEY(job_id,ordinal),
 UNIQUE(job_id,source_ref)
) WITHOUT ROWID;
CREATE INDEX knowledge_results_message ON knowledge_results(creator_account_id,message_id,job_id);
CREATE INDEX knowledge_results_chat ON knowledge_results(creator_account_id,conversation_id,job_id);
CREATE INDEX knowledge_results_participant ON knowledge_results(creator_account_id,participant_id,job_id);
CREATE INDEX knowledge_jobs_account ON knowledge_jobs(creator_account_id,job_id);
CREATE INDEX knowledge_intent_children ON text_analysis_intents(enrollment_id,job_id);

ALTER TABLE knowledge_jobs ADD COLUMN terminal_profile TEXT REFERENCES knowledge_result_profiles(digest) ON DELETE RESTRICT;
ALTER TABLE knowledge_jobs ADD COLUMN retry_sha256 TEXT
 CHECK(retry_sha256 IS NULL OR (length(retry_sha256)=64 AND retry_sha256 NOT GLOB '*[^0-9a-f]*'));
CREATE INDEX knowledge_jobs_terminal_profile ON knowledge_jobs(terminal_profile) WHERE terminal_profile IS NOT NULL;

CREATE TRIGGER knowledge_profile_new BEFORE INSERT ON knowledge_result_profiles
WHEN EXISTS(SELECT 1 FROM knowledge_result_profiles WHERE digest=NEW.digest)
BEGIN SELECT RAISE(ABORT,'knowledge_profile_insert'); END;
CREATE TRIGGER knowledge_profile_fixed BEFORE UPDATE ON knowledge_result_profiles
BEGIN SELECT RAISE(ABORT,'knowledge_profile_immutable'); END;
CREATE TRIGGER knowledge_profile_referenced BEFORE DELETE ON knowledge_result_profiles
WHEN EXISTS(SELECT 1 FROM knowledge_seals WHERE profile_sha256=OLD.digest)
 OR EXISTS(SELECT 1 FROM knowledge_jobs WHERE terminal_profile=OLD.digest)
BEGIN SELECT RAISE(ABORT,'knowledge_profile_referenced'); END;
CREATE TRIGGER knowledge_seal_fixed BEFORE UPDATE ON knowledge_seals
BEGIN SELECT RAISE(ABORT,'knowledge_seal_immutable'); END;
CREATE TRIGGER knowledge_result_fixed BEFORE UPDATE ON knowledge_results
BEGIN SELECT RAISE(ABORT,'knowledge_result_immutable'); END;
CREATE TRIGGER knowledge_job_origin_unique BEFORE INSERT ON knowledge_jobs
WHEN EXISTS(SELECT 1 FROM knowledge_seals WHERE job_id=NEW.job_id)
 OR EXISTS(SELECT 1 FROM knowledge_seals WHERE contribution_id=NEW.contribution_id)
 OR NEW.terminal_profile IS NOT NULL OR NEW.retry_sha256 IS NOT NULL
BEGIN SELECT RAISE(ABORT,'knowledge_origin_conflict'); END;

CREATE TRIGGER knowledge_legacy_origin_conflict BEFORE INSERT ON knowledge_contributions
WHEN EXISTS(SELECT 1 FROM knowledge_seals WHERE job_id=NEW.job_id)
 OR EXISTS(SELECT 1 FROM knowledge_seals WHERE contribution_id=NEW.contribution_id)
BEGIN SELECT RAISE(ABORT,'knowledge_origin_conflict'); END;

CREATE TRIGGER knowledge_preview_intent_conflict BEFORE INSERT ON text_analysis_intents
WHEN NEW.authority_kind='preview' AND EXISTS(SELECT 1 FROM knowledge_seals WHERE job_id=NEW.job_id)
BEGIN SELECT RAISE(ABORT,'knowledge_origin_conflict'); END;

CREATE TRIGGER knowledge_preview_output_conflict BEFORE INSERT ON text_analysis_preview_outputs
WHEN EXISTS(SELECT 1 FROM knowledge_seals WHERE job_id=NEW.job_id)
BEGIN SELECT RAISE(ABORT,'knowledge_origin_conflict'); END;

CREATE VIEW knowledge_sealing_clock AS
 SELECT unixepoch('subsec') AS sampled_at, 2.0 AS seal_clock_tolerance_seconds;

CREATE VIEW knowledge_active_attempts AS
 SELECT j.job_id,j.attempt_fence,j.job_attempt_id,j.lease_expires_at,a.claimed_at
 FROM knowledge_jobs j JOIN knowledge_attempts a
 ON a.job_id=j.job_id AND a.attempt_fence=j.attempt_fence AND a.job_attempt_id=j.job_attempt_id
 WHERE j.state='running'
  AND typeof(j.lease_expires_at) IN ('integer','real')
  AND abs(CAST(j.lease_expires_at AS REAL))<=1.7976931348623157e308
  AND typeof(a.claimed_at) IN ('integer','real')
  AND a.claimed_at BETWEEN -1.7976931348623157e308 AND 1.7976931348623157e308;

CREATE VIEW knowledge_origin_exclusions AS
 SELECT job_id FROM text_analysis_preview_outputs
 UNION ALL SELECT job_id FROM text_analysis_intents WHERE authority_kind='preview'
 UNION ALL SELECT job_id FROM knowledge_contributions;

CREATE TRIGGER knowledge_seal_proof BEFORE INSERT ON knowledge_seals
BEGIN
 SELECT CASE WHEN EXISTS(SELECT 1 FROM knowledge_seals WHERE job_id=NEW.job_id)
  OR EXISTS(SELECT 1 FROM knowledge_seals WHERE contribution_id=NEW.contribution_id)
  OR EXISTS(SELECT 1 FROM knowledge_origin_exclusions WHERE job_id=NEW.job_id)
  OR EXISTS(SELECT 1 FROM knowledge_retired_intents WHERE installation_id=NEW.installation_id AND request_id=NEW.job_id)
  OR EXISTS(SELECT 1 FROM knowledge_contributions WHERE contribution_id=NEW.contribution_id)
  THEN RAISE(ABORT,'knowledge_seal_conflict') END;
 SELECT CASE WHEN NOT EXISTS(
  SELECT 1 FROM knowledge_jobs j JOIN knowledge_active_attempts a USING(job_id)
  JOIN knowledge_result_profiles p ON p.digest=NEW.profile_sha256
  CROSS JOIN knowledge_sealing_clock clock
  WHERE j.job_id=NEW.job_id AND j.request_id=NEW.job_id AND j.contribution_id=NEW.contribution_id
   AND j.spec_sha256=NEW.spec_sha256 AND j.installation_id=NEW.installation_id
   AND j.creator_account_id=NEW.creator_account_id AND j.profile=p.document
   AND j.created_at=NEW.created_at AND json_extract(j.spec,'$.organization_id')=NEW.organization_id
   AND json_extract(j.spec,'$.algorithm_profile_sha256')=NEW.profile_sha256
   AND json_extract(j.spec,'$.input.source_count')=NEW.member_count
   AND a.attempt_fence=NEW.sealing_attempt_fence AND a.job_attempt_id=NEW.sealing_job_attempt_id
   AND a.claimed_at<=NEW.sealed_at AND a.lease_expires_at>NEW.sealed_at
   AND a.claimed_at<=clock.sampled_at AND a.lease_expires_at>clock.sampled_at
   AND abs(NEW.sealed_at-clock.sampled_at)<=clock.seal_clock_tolerance_seconds
   AND (NEW.source_valid_until IS NULL OR NEW.source_valid_until>NEW.sealed_at))
 THEN RAISE(ABORT,'knowledge_seal_unproved') END;
END;

CREATE TRIGGER knowledge_result_proof BEFORE INSERT ON knowledge_results
WHEN EXISTS(SELECT 1 FROM knowledge_results WHERE job_id=NEW.job_id
  AND (ordinal=NEW.ordinal OR source_ref=NEW.source_ref))
 OR NOT EXISTS(
  SELECT 1 FROM knowledge_seals k JOIN knowledge_sources s ON s.job_id=k.job_id
  JOIN knowledge_active_attempts sealer ON sealer.job_id=k.job_id
   AND sealer.attempt_fence=k.sealing_attempt_fence AND sealer.job_attempt_id=k.sealing_job_attempt_id
  JOIN knowledge_members m ON m.job_id=s.job_id AND m.ordinal=s.ordinal
  JOIN knowledge_attempts a ON a.job_id=m.job_id AND a.attempt_fence=m.producing_attempt_fence
   AND a.job_attempt_id=m.producing_job_attempt_id
  CROSS JOIN knowledge_sealing_clock clock
  WHERE k.job_id=NEW.job_id AND s.ordinal=NEW.ordinal AND NEW.ordinal<k.member_count
   AND sealer.claimed_at<=k.sealed_at AND sealer.lease_expires_at>k.sealed_at
   AND sealer.claimed_at<=clock.sampled_at AND sealer.lease_expires_at>clock.sampled_at
   AND abs(k.sealed_at-clock.sampled_at)<=clock.seal_clock_tolerance_seconds
   AND NOT EXISTS(SELECT 1 FROM knowledge_origin_exclusions WHERE job_id=k.job_id)
   AND NOT EXISTS(SELECT 1 FROM knowledge_retired_intents WHERE installation_id=k.installation_id AND request_id=k.job_id)
   AND NOT EXISTS(SELECT 1 FROM knowledge_contributions WHERE contribution_id=k.contribution_id)
   AND s.creator_account_id=k.creator_account_id AND s.creator_account_id=NEW.creator_account_id
   AND s.conversation_id=NEW.conversation_id AND s.message_id=NEW.message_id
   AND s.participant_id=NEW.participant_id AND s.source_ref=NEW.source_ref
   AND json_extract(s.document,'$.source.account_scope')=k.account_ref
   AND json_extract(s.document,'$.source.source_version')=NEW.source_version
   AND json_extract(s.document,'$.source_revision')=NEW.source_revision
   AND json_extract(s.document,'$.text_sha256')=NEW.text_sha256
   AND json_extract(m.identity,'$.source_member_sha256')=NEW.source_member_sha256
   AND m.producing_attempt_fence=NEW.producing_attempt_fence
   AND m.producing_job_attempt_id=NEW.producing_job_attempt_id
   AND a.attempt_fence<=k.sealing_attempt_fence
   AND typeof(a.claimed_at) IN ('integer','real')
   AND a.claimed_at BETWEEN -1.7976931348623157e308 AND 1.7976931348623157e308
   AND json_extract(CAST(NEW.payload AS TEXT),'$.schema_version')='nlp-result.v4'
   AND json_extract(CAST(NEW.payload AS TEXT),'$.profile_sha256')=k.profile_sha256)
BEGIN SELECT RAISE(ABORT,'knowledge_member_unproved'); END;

CREATE TRIGGER knowledge_result_delete BEFORE DELETE ON knowledge_results
WHEN EXISTS(SELECT 1 FROM knowledge_seals WHERE job_id=OLD.job_id)
BEGIN SELECT RAISE(ABORT,'knowledge_result_group_required'); END;

DROP TRIGGER knowledge_job_spec_immutable;
CREATE TRIGGER knowledge_job_spec_immutable BEFORE UPDATE ON knowledge_jobs
WHEN NEW.spec IS NOT OLD.spec OR typeof(NEW.spec) IS NOT typeof(OLD.spec)
 OR NEW.spec_sha256 IS NOT OLD.spec_sha256
 OR NEW.job_id IS NOT OLD.job_id OR NEW.request_id IS NOT OLD.request_id
 OR NEW.installation_id IS NOT OLD.installation_id OR NEW.contribution_id IS NOT OLD.contribution_id
 OR NEW.creator_account_id IS NOT OLD.creator_account_id
 OR ((NEW.profile IS NOT OLD.profile OR typeof(NEW.profile) IS NOT typeof(OLD.profile)
  OR NEW.terminal_profile IS NOT OLD.terminal_profile
  OR NEW.retry_sha256 IS NOT OLD.retry_sha256) AND NOT(
  OLD.state='running' AND NEW.state='failed' AND NEW.profile IS X''
  AND NEW.terminal_profile IS NOT NULL AND NEW.retry_sha256 IS NOT NULL
  AND NEW.job_attempt_id IS NULL AND NEW.lease_expires_at IS NULL
  AND NEW.attempt_fence=OLD.attempt_fence AND OLD.terminal_profile IS NULL AND OLD.retry_sha256 IS NULL
  AND json_type(OLD.spec,'$.input.source_count') IS 'integer'
  AND json_extract(OLD.spec,'$.input.source_count') IS 1
  AND (SELECT count(*) FROM knowledge_sources WHERE job_id=OLD.job_id)=1
  AND NOT EXISTS(SELECT 1 FROM knowledge_members WHERE job_id=OLD.job_id)
  AND NOT EXISTS(SELECT 1 FROM knowledge_origin_exclusions WHERE job_id=OLD.job_id)
  AND NOT EXISTS(SELECT 1 FROM knowledge_retired_intents WHERE installation_id=OLD.installation_id AND request_id=OLD.job_id)
  AND NOT EXISTS(SELECT 1 FROM knowledge_contributions WHERE contribution_id=OLD.contribution_id)
  AND EXISTS(SELECT 1 FROM knowledge_active_attempts
   WHERE job_id=OLD.job_id AND claimed_at<=unixepoch('now','subsec')
    AND lease_expires_at>unixepoch('now','subsec'))
  AND EXISTS(SELECT 1 FROM text_analysis_intents
   WHERE job_id=OLD.job_id AND contribution_id=OLD.contribution_id AND installation_id=OLD.installation_id
    AND creator_account_id=OLD.creator_account_id AND spec_sha256=OLD.spec_sha256
    AND authority_kind='license' AND enrollment_id IS NOT NULL AND state='running')
  AND EXISTS(SELECT 1 FROM knowledge_result_profiles
   WHERE digest=NEW.terminal_profile AND document=OLD.profile
    AND digest=json_extract(OLD.spec,'$.algorithm_profile_sha256'))))
BEGIN SELECT RAISE(ABORT,'knowledge_job_immutable'); END;

CREATE TRIGGER knowledge_intent_context_class BEFORE UPDATE OF context ON text_analysis_intents
WHEN typeof(NEW.context) IS NOT typeof(OLD.context)
BEGIN SELECT RAISE(ABORT,'text_analysis_intent_immutable'); END;

DROP TRIGGER knowledge_job_terminal;
CREATE TRIGGER knowledge_job_terminal BEFORE UPDATE ON knowledge_jobs
WHEN OLD.state IN ('committed','failed') OR NEW.attempt_fence<OLD.attempt_fence
 OR EXISTS(SELECT 1 FROM knowledge_seals WHERE job_id=OLD.job_id)
BEGIN SELECT RAISE(ABORT,'knowledge_job_terminal'); END;

DROP TRIGGER knowledge_retire_intent;
CREATE TRIGGER knowledge_retire_intent BEFORE DELETE ON knowledge_jobs
WHEN NOT EXISTS(SELECT 1 FROM knowledge_seals WHERE job_id=OLD.job_id)
BEGIN
 INSERT OR IGNORE INTO knowledge_retired_intents VALUES(OLD.installation_id,OLD.request_id,OLD.spec_sha256);
 INSERT INTO knowledge_retirement_epochs VALUES(OLD.creator_account_id,
  coalesce((SELECT json_extract(document,'$.source.account_scope') FROM knowledge_sources WHERE job_id=OLD.job_id LIMIT 1),''),1)
 ON CONFLICT(creator_account_id) DO UPDATE SET epoch=epoch+1,
  account_ref=CASE WHEN excluded.account_ref!='' THEN excluded.account_ref ELSE account_ref END;
END;

DROP TRIGGER text_analysis_job_retire;
CREATE TRIGGER text_analysis_job_retire BEFORE DELETE ON knowledge_jobs
WHEN NOT EXISTS(SELECT 1 FROM knowledge_seals WHERE job_id=OLD.job_id)
BEGIN
 UPDATE text_analysis_intents SET state='result_deleted',confirmation=NULL,terminal_reason='source_retired'
 WHERE job_id=OLD.job_id;
END;

-- A sealed job remains running until cleanup. The legacy change triggers retain their scope.
CREATE TRIGGER knowledge_result_publish AFTER INSERT ON knowledge_results
BEGIN INSERT INTO analytics_change_requests VALUES(NEW.creator_account_id,'message',NEW.message_id,2,0); END;

CREATE TABLE knowledge_retiring(job_id TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TRIGGER knowledge_retired_origin_conflict BEFORE INSERT ON knowledge_retired_intents
WHEN NOT EXISTS(SELECT 1 FROM knowledge_retiring WHERE job_id=NEW.request_id)
 AND EXISTS(SELECT 1 FROM knowledge_seals WHERE installation_id=NEW.installation_id AND job_id=NEW.request_id)
BEGIN SELECT RAISE(ABORT,'knowledge_origin_conflict'); END;

CREATE TRIGGER knowledge_seal_cleanup_complete BEFORE DELETE ON knowledge_jobs
WHEN NOT EXISTS(SELECT 1 FROM knowledge_retiring WHERE job_id=OLD.job_id)
 AND EXISTS(SELECT 1 FROM knowledge_seals k WHERE k.job_id=OLD.job_id
  AND k.member_count!=(SELECT count(*) FROM knowledge_results WHERE job_id=k.job_id))
BEGIN SELECT RAISE(ABORT,'knowledge_seal_incomplete'); END;

CREATE VIEW knowledge_uncommitted_receipts AS
 SELECT k.job_id FROM knowledge_seals k JOIN text_analysis_intents i
 ON i.job_id=k.job_id OR i.contribution_id=k.contribution_id
 WHERE i.state IS NOT 'committed' OR i.authority_kind IS NOT 'license'
  OR i.job_id IS NOT k.job_id OR i.contribution_id IS NOT k.contribution_id
  OR i.installation_id IS NOT k.installation_id OR i.creator_account_id IS NOT k.creator_account_id
  OR i.spec_sha256 IS NOT k.spec_sha256;

CREATE TRIGGER knowledge_seal_cleanup_receipt BEFORE DELETE ON knowledge_jobs
WHEN NOT EXISTS(SELECT 1 FROM knowledge_retiring WHERE job_id=OLD.job_id)
 AND EXISTS(SELECT 1 FROM knowledge_uncommitted_receipts WHERE job_id=OLD.job_id)
BEGIN SELECT RAISE(ABORT,'knowledge_seal_receipt_uncommitted'); END;

CREATE TRIGGER knowledge_seal_source_unresolved BEFORE DELETE ON knowledge_sources
WHEN EXISTS(SELECT 1 FROM knowledge_seals WHERE job_id=OLD.job_id)
 AND NOT EXISTS(SELECT 1 FROM knowledge_retiring WHERE job_id=OLD.job_id)
 AND NOT EXISTS(SELECT 1 FROM knowledge_results WHERE job_id=OLD.job_id AND ordinal=OLD.ordinal)
BEGIN SELECT RAISE(ABORT,'knowledge_seal_source_unresolved'); END;

CREATE TRIGGER knowledge_retiring_apply AFTER INSERT ON knowledge_retiring
BEGIN
 DELETE FROM knowledge_seals WHERE job_id=NEW.job_id;
 DELETE FROM knowledge_retiring WHERE job_id=NEW.job_id;
END;

CREATE VIEW knowledge_result_locations AS
 SELECT job_id,creator_account_id,conversation_id,message_id,participant_id FROM knowledge_results
 UNION ALL
 SELECT s.job_id,s.creator_account_id,s.conversation_id,s.message_id,s.participant_id
 FROM knowledge_sources s JOIN knowledge_seals k ON k.job_id=s.job_id
 WHERE NOT EXISTS(SELECT 1 FROM knowledge_results r WHERE r.job_id=s.job_id AND r.ordinal=s.ordinal);

CREATE TRIGGER knowledge_seal_retire BEFORE DELETE ON knowledge_seals
BEGIN
 SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM knowledge_retiring WHERE job_id=OLD.job_id)
  THEN RAISE(ABORT,'knowledge_retirement_required') END;
 -- Match both legacy change requests, from the job and its contribution.
 INSERT INTO analytics_change_requests
 SELECT creator_account_id,'message',message_id,2,1 FROM knowledge_result_locations WHERE job_id=OLD.job_id;
 INSERT INTO analytics_change_requests
 SELECT creator_account_id,'message',message_id,2,1 FROM knowledge_result_locations WHERE job_id=OLD.job_id;
 DELETE FROM knowledge_jobs WHERE job_id=OLD.job_id;
 INSERT OR IGNORE INTO knowledge_retired_intents VALUES(OLD.installation_id,OLD.job_id,OLD.spec_sha256);
 INSERT INTO knowledge_retirement_epochs VALUES(OLD.creator_account_id,
  CASE WHEN OLD.member_count=0 THEN '' ELSE OLD.account_ref END,1)
 ON CONFLICT(creator_account_id) DO UPDATE SET epoch=epoch+1,
  account_ref=CASE WHEN excluded.account_ref!='' THEN excluded.account_ref ELSE account_ref END;
 UPDATE text_analysis_intents SET state='result_deleted',confirmation=NULL,terminal_reason='source_retired'
 WHERE job_id=OLD.job_id AND state!='result_deleted';
END;

CREATE TRIGGER knowledge_seal_profile_release AFTER DELETE ON knowledge_seals
BEGIN
 DELETE FROM knowledge_result_profiles WHERE digest=OLD.profile_sha256
  AND NOT EXISTS(SELECT 1 FROM knowledge_seals WHERE profile_sha256=OLD.profile_sha256)
  AND NOT EXISTS(SELECT 1 FROM knowledge_jobs WHERE terminal_profile=OLD.profile_sha256);
END;
CREATE TRIGGER knowledge_failed_profile_release AFTER DELETE ON knowledge_jobs
WHEN OLD.terminal_profile IS NOT NULL
BEGIN
 DELETE FROM knowledge_result_profiles WHERE digest=OLD.terminal_profile
  AND NOT EXISTS(SELECT 1 FROM knowledge_seals WHERE profile_sha256=OLD.terminal_profile)
  AND NOT EXISTS(SELECT 1 FROM knowledge_jobs WHERE terminal_profile=OLD.terminal_profile);
END;

CREATE TRIGGER knowledge_result_message_delete BEFORE DELETE ON account_messages
BEGIN
 INSERT INTO knowledge_retiring SELECT DISTINCT job_id FROM knowledge_result_locations
 WHERE creator_account_id=OLD.creator_account_id AND message_id=OLD.message_id;
END;
CREATE TRIGGER knowledge_result_message_insert AFTER INSERT ON account_messages
BEGIN
 INSERT INTO knowledge_retiring SELECT DISTINCT job_id FROM knowledge_result_locations
 WHERE creator_account_id=NEW.creator_account_id AND message_id=NEW.message_id;
END;
CREATE TRIGGER knowledge_result_message_change BEFORE UPDATE ON account_messages
WHEN NEW.text IS NOT OLD.text OR NEW.sent_at IS NOT OLD.sent_at OR NEW.direction IS NOT OLD.direction
 OR NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.message_id IS NOT OLD.message_id
 OR NEW.sender_platform_user_id IS NOT OLD.sender_platform_user_id OR NEW.chat_id IS NOT OLD.chat_id
 OR NEW.is_deleted IS NOT OLD.is_deleted OR NEW.upstream_updated_at IS NOT OLD.upstream_updated_at
 OR NEW.content_hash IS NOT OLD.content_hash OR NEW.winning_stream_epoch IS NOT OLD.winning_stream_epoch
 OR NEW.winning_source_seq IS NOT OLD.winning_source_seq OR NEW.lifecycle_origin IS NOT OLD.lifecycle_origin
 OR NEW.lifecycle_started_at IS NOT OLD.lifecycle_started_at OR NEW.event_kind_json IS NOT OLD.event_kind_json
BEGIN
 INSERT INTO knowledge_retiring SELECT DISTINCT job_id FROM knowledge_result_locations
 WHERE creator_account_id=OLD.creator_account_id AND message_id=OLD.message_id;
END;
CREATE TRIGGER knowledge_result_chat_delete BEFORE DELETE ON account_chats
BEGIN
 INSERT INTO knowledge_retiring SELECT DISTINCT job_id FROM knowledge_result_locations
 WHERE creator_account_id=OLD.creator_account_id AND conversation_id=OLD.chat_id;
END;
CREATE TRIGGER knowledge_result_chat_insert AFTER INSERT ON account_chats
BEGIN
 INSERT INTO knowledge_retiring SELECT DISTINCT job_id FROM knowledge_result_locations
 WHERE creator_account_id=NEW.creator_account_id AND conversation_id=NEW.chat_id;
END;
CREATE TRIGGER knowledge_result_chat_change BEFORE UPDATE ON account_chats
WHEN NEW.is_deleted IS NOT OLD.is_deleted OR NEW.platform_user_id IS NOT OLD.platform_user_id
 OR NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.chat_id IS NOT OLD.chat_id
BEGIN
 INSERT INTO knowledge_retiring SELECT DISTINCT job_id FROM knowledge_result_locations
 WHERE creator_account_id=OLD.creator_account_id AND conversation_id=OLD.chat_id;
END;
CREATE TRIGGER knowledge_result_account_delete BEFORE DELETE ON account_heads
BEGIN
 INSERT INTO knowledge_retiring SELECT job_id FROM knowledge_seals WHERE creator_account_id=OLD.creator_account_id;
END;
CREATE TRIGGER knowledge_result_account_move BEFORE UPDATE OF creator_account_id ON account_heads
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id
BEGIN
 INSERT INTO knowledge_retiring SELECT job_id FROM knowledge_seals WHERE creator_account_id=OLD.creator_account_id;
END;
CREATE TRIGGER knowledge_result_account_insert AFTER INSERT ON account_heads
BEGIN
 INSERT INTO knowledge_retiring SELECT DISTINCT job_id FROM knowledge_result_locations WHERE creator_account_id=NEW.creator_account_id;
END;

CREATE VIEW knowledge_result_entities AS
 SELECT job_id,creator_account_id,'message' AS kind,message_id AS entity FROM knowledge_result_locations
 UNION ALL SELECT job_id,creator_account_id,'chat',conversation_id FROM knowledge_result_locations;
CREATE TRIGGER knowledge_result_tombstone_insert AFTER INSERT ON entity_tombstones
BEGIN
 INSERT INTO knowledge_retiring SELECT DISTINCT job_id FROM knowledge_result_entities
 WHERE creator_account_id=NEW.creator_account_id AND kind=NEW.entity_kind AND entity=NEW.entity_id;
END;
CREATE TRIGGER knowledge_result_tombstone_update AFTER UPDATE OF creator_account_id,entity_kind,entity_id ON entity_tombstones
BEGIN
 INSERT INTO knowledge_retiring SELECT DISTINCT job_id FROM knowledge_result_entities
 WHERE creator_account_id=NEW.creator_account_id AND kind=NEW.entity_kind AND entity=NEW.entity_id;
END;
CREATE VIEW knowledge_result_barriers AS
 SELECT r.*,m.lifecycle_origin,m.lifecycle_started_at FROM (
  SELECT job_id,creator_account_id,message_id,'message' AS kind,message_id AS key FROM knowledge_result_locations
  UNION ALL SELECT job_id,creator_account_id,message_id,'conversation',conversation_id FROM knowledge_result_locations
  UNION ALL SELECT job_id,creator_account_id,message_id,'account','*' FROM knowledge_result_locations
 ) r JOIN account_messages m USING(creator_account_id,message_id);
CREATE TRIGGER knowledge_result_barrier_insert AFTER INSERT ON deletion_barriers WHEN NEW.scope_kind!='participant'
BEGIN
 INSERT INTO knowledge_retiring SELECT DISTINCT job_id FROM knowledge_result_barriers
 WHERE creator_account_id=NEW.creator_account_id AND kind=NEW.scope_kind AND key=NEW.scope_key
  AND (lifecycle_origin!='creator_import' OR lifecycle_started_at IS NULL OR NEW.deleted_at>=lifecycle_started_at);
END;
CREATE TRIGGER knowledge_result_barrier_update
AFTER UPDATE OF creator_account_id,scope_kind,scope_key,deleted_at ON deletion_barriers WHEN NEW.scope_kind!='participant'
BEGIN
 INSERT INTO knowledge_retiring SELECT DISTINCT job_id FROM knowledge_result_barriers
 WHERE creator_account_id=NEW.creator_account_id AND kind=NEW.scope_kind AND key=NEW.scope_key
  AND (lifecycle_origin!='creator_import' OR lifecycle_started_at IS NULL OR NEW.deleted_at>=lifecycle_started_at);
END;
CREATE TRIGGER knowledge_result_participant AFTER UPDATE OF creator_account_id,chat_id,deleted_at ON participant_deletion_chat_scopes
BEGIN
 INSERT INTO knowledge_retiring
 SELECT DISTINCT r.job_id FROM knowledge_result_locations r JOIN account_messages m USING(creator_account_id,message_id)
 WHERE r.creator_account_id=NEW.creator_account_id AND r.conversation_id=NEW.chat_id
  AND (m.lifecycle_origin!='creator_import' OR m.lifecycle_started_at IS NULL OR NEW.deleted_at>=m.lifecycle_started_at);
END;

CREATE TABLE knowledge_meter (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1),
 live_jobs INTEGER NOT NULL CHECK(typeof(live_jobs)='integer' AND live_jobs>=0),
 live_bytes INTEGER NOT NULL CHECK(typeof(live_bytes)='integer' AND live_bytes>=0),
 exempt_bytes INTEGER NOT NULL CHECK(typeof(exempt_bytes)='integer' AND exempt_bytes>=0),
 compact_bytes INTEGER NOT NULL CHECK(typeof(compact_bytes)='integer' AND compact_bytes>=0)
);
CREATE VIEW knowledge_job_cost AS
 SELECT j.job_id,j.state IN ('prepared','pending','running') AS active,
 i.authority_kind IS NOT 'preview' AS full,coalesce(length(i.context),0) AS context_bytes,
 length(j.spec)+length(j.profile)
  +coalesce((SELECT sum(length(document)) FROM knowledge_sources WHERE job_id=j.job_id),0)
  +coalesce((SELECT sum(length(document)) FROM knowledge_members WHERE job_id=j.job_id),0) AS bytes
 FROM knowledge_jobs j LEFT JOIN text_analysis_intents i USING(job_id);
INSERT INTO knowledge_meter SELECT 1,coalesce(sum(active),0),coalesce(sum(active*(bytes+context_bytes)),0),
 coalesce(sum((1-active)*full*bytes),0)+(SELECT coalesce(sum(length(context)),0) FROM text_analysis_intents
  WHERE authority_kind='license' AND state IN ('committed','failed','result_deleted')),0
 FROM knowledge_job_cost;

CREATE VIEW knowledge_delta(n,b,e,d) AS SELECT NULL,NULL,NULL,NULL WHERE 0;
CREATE TRIGGER knowledge_meter_apply INSTEAD OF INSERT ON knowledge_delta
BEGIN
 UPDATE knowledge_meter SET live_jobs=live_jobs+NEW.n,live_bytes=live_bytes+NEW.b,
  exempt_bytes=exempt_bytes+NEW.e,compact_bytes=compact_bytes+NEW.d WHERE singleton=1
  AND typeof(live_jobs+NEW.n)='integer' AND live_jobs+NEW.n>=0
  AND typeof(live_bytes+NEW.b)='integer' AND live_bytes+NEW.b>=0
  AND typeof(exempt_bytes+NEW.e)='integer' AND exempt_bytes+NEW.e>=0
  AND typeof(compact_bytes+NEW.d)='integer' AND compact_bytes+NEW.d>=0;
 SELECT CASE WHEN changes()!=1 THEN RAISE(ABORT,'knowledge_capacity_invalid') END;
END;
CREATE TRIGGER knowledge_meter_no_delete BEFORE DELETE ON knowledge_meter
BEGIN SELECT RAISE(ABORT,'knowledge_capacity_invalid'); END;
CREATE TRIGGER knowledge_meter_no_replace BEFORE INSERT ON knowledge_meter
WHEN EXISTS(SELECT 1 FROM knowledge_meter)
BEGIN SELECT RAISE(ABORT,'knowledge_capacity_invalid'); END;
CREATE TRIGGER knowledge_meter_fixed_identity BEFORE UPDATE OF singleton ON knowledge_meter
BEGIN SELECT RAISE(ABORT,'knowledge_capacity_invalid'); END;

CREATE TRIGGER knowledge_meter_job_insert AFTER INSERT ON knowledge_jobs
BEGIN
 INSERT INTO knowledge_delta SELECT active,active*(bytes+context_bytes),(1-active)*full*bytes,0
 FROM knowledge_job_cost WHERE job_id=NEW.job_id;
END;
CREATE TRIGGER knowledge_meter_job_delete BEFORE DELETE ON knowledge_jobs
BEGIN
 INSERT INTO knowledge_delta SELECT -active,-active*(bytes+context_bytes),-(1-active)*full*bytes,
  -coalesce(length(OLD.retry_sha256),0) FROM knowledge_job_cost WHERE job_id=OLD.job_id;
END;
CREATE TRIGGER knowledge_meter_job_update AFTER UPDATE OF state,profile,retry_sha256 ON knowledge_jobs
WHEN (OLD.state IN ('prepared','pending','running')) IS NOT (NEW.state IN ('prepared','pending','running'))
 OR OLD.profile IS NOT NEW.profile OR OLD.retry_sha256 IS NOT NEW.retry_sha256
BEGIN
 INSERT INTO knowledge_delta
 SELECT active-was_active,active*(bytes+context_bytes)-was_active*(old_bytes+context_bytes),
  full*((1-active)*bytes-(1-was_active)*old_bytes),coalesce(length(NEW.retry_sha256),0)-coalesce(length(OLD.retry_sha256),0)
 FROM (SELECT *,OLD.state IN ('prepared','pending','running') AS was_active,
  bytes-length(NEW.profile)+length(OLD.profile) AS old_bytes FROM knowledge_job_cost WHERE job_id=NEW.job_id);
END;

-- Direct child deletions still have a parent. Cascades were charged in the job trigger.
CREATE VIEW knowledge_job_class AS
 SELECT j.job_id,j.state IN ('prepared','pending','running') AS active,
  i.authority_kind IS NOT 'preview' AS full
 FROM knowledge_jobs j LEFT JOIN text_analysis_intents i USING(job_id);
CREATE TRIGGER knowledge_meter_source_insert AFTER INSERT ON knowledge_sources
BEGIN
 INSERT INTO knowledge_delta SELECT 0,active*length(NEW.document),(1-active)*full*length(NEW.document),0
 FROM knowledge_job_class WHERE job_id=NEW.job_id;
END;
CREATE TRIGGER knowledge_meter_source_delete AFTER DELETE ON knowledge_sources
BEGIN
 INSERT INTO knowledge_delta SELECT 0,-active*length(OLD.document),-(1-active)*full*length(OLD.document),0
 FROM knowledge_job_class WHERE job_id=OLD.job_id;
END;
CREATE TRIGGER knowledge_meter_member_insert AFTER INSERT ON knowledge_members
BEGIN
 INSERT INTO knowledge_delta SELECT 0,active*length(NEW.document),(1-active)*full*length(NEW.document),0
 FROM knowledge_job_class WHERE job_id=NEW.job_id;
END;
CREATE TRIGGER knowledge_meter_member_delete AFTER DELETE ON knowledge_members
BEGIN
 INSERT INTO knowledge_delta SELECT 0,-active*length(OLD.document),-(1-active)*full*length(OLD.document),0
 FROM knowledge_job_class WHERE job_id=OLD.job_id;
END;

CREATE TRIGGER knowledge_meter_intent_insert AFTER INSERT ON text_analysis_intents
BEGIN
 INSERT INTO knowledge_delta
 SELECT 0,active*length(NEW.context),-(1-active)*(NEW.authority_kind='preview')*bytes,0
 FROM knowledge_job_cost WHERE job_id=NEW.job_id;
 INSERT INTO knowledge_delta VALUES(0,0,
  (NEW.authority_kind='license' AND NEW.state IN ('committed','failed','result_deleted'))*length(NEW.context),0);
END;
CREATE TRIGGER knowledge_meter_intent_state AFTER UPDATE OF state ON text_analysis_intents
WHEN NEW.authority_kind='license' AND NEW.state IS NOT OLD.state
BEGIN
 INSERT INTO knowledge_delta VALUES(0,0,length(NEW.context)*
  ((NEW.state IN ('committed','failed','result_deleted'))-(OLD.state IN ('committed','failed','result_deleted'))),0);
END;
CREATE TRIGGER knowledge_meter_profile_insert AFTER INSERT ON knowledge_result_profiles
BEGIN INSERT INTO knowledge_delta VALUES(0,0,0,length(NEW.document)); END;
CREATE TRIGGER knowledge_meter_profile_delete AFTER DELETE ON knowledge_result_profiles
BEGIN INSERT INTO knowledge_delta VALUES(0,0,0,-length(OLD.document)); END;
CREATE TRIGGER knowledge_meter_seal_insert AFTER INSERT ON knowledge_seals
BEGIN INSERT INTO knowledge_delta VALUES(0,0,0,length(NEW.spec_z)); END;
CREATE TRIGGER knowledge_meter_seal_delete AFTER DELETE ON knowledge_seals
BEGIN INSERT INTO knowledge_delta VALUES(0,0,0,-length(OLD.spec_z)); END;
CREATE TRIGGER knowledge_meter_result_insert AFTER INSERT ON knowledge_results
BEGIN INSERT INTO knowledge_delta VALUES(0,0,0,length(NEW.payload)); END;
CREATE TRIGGER knowledge_meter_result_delete AFTER DELETE ON knowledge_results
BEGIN INSERT INTO knowledge_delta VALUES(0,0,0,-length(OLD.payload)); END;
