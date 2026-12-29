-- The previous table required a deadline for every non-empty result.
-- Rebuild both sides of the cascading foreign key together. Keep the staging
-- records inside this database and transaction. Restore the original triggers
-- after copying the records so no publication, deletion or count runs twice.
CREATE TABLE retained_seals AS SELECT * FROM knowledge_seals;
CREATE TABLE retained_results AS SELECT * FROM knowledge_results;
DROP TABLE knowledge_results;
DROP TABLE knowledge_seals;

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
 -- The signed deadline describes the source policy at issue. A later policy does not alter it.
 issued_days INTEGER DEFAULT 90 CHECK(issued_days IS NULL OR (typeof(issued_days)='integer' AND issued_days>0)),
 CHECK((member_count=0 OR issued_days IS NULL)=(source_valid_until IS NULL)),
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

-- All prior results used the 90-day source policy.
INSERT INTO knowledge_seals SELECT *,90 FROM retained_seals;
INSERT INTO knowledge_results SELECT * FROM retained_results;
DROP TABLE retained_results;
DROP TABLE retained_seals;

CREATE TRIGGER knowledge_seal_fixed BEFORE UPDATE ON knowledge_seals
BEGIN SELECT RAISE(ABORT,'knowledge_seal_immutable'); END;
CREATE TRIGGER knowledge_result_fixed BEFORE UPDATE ON knowledge_results
BEGIN SELECT RAISE(ABORT,'knowledge_result_immutable'); END;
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
  WHERE j.job_id=NEW.job_id AND j.request_id=NEW.job_id AND j.contribution_id=NEW.contribution_id
   AND j.spec_sha256=NEW.spec_sha256 AND j.installation_id=NEW.installation_id
   AND j.creator_account_id=NEW.creator_account_id AND j.profile=p.document
   AND j.created_at=NEW.created_at AND json_extract(j.spec,'$.organization_id')=NEW.organization_id
   AND json_extract(j.spec,'$.algorithm_profile_sha256')=NEW.profile_sha256
   AND json_extract(j.spec,'$.input.source_count')=NEW.member_count
   AND a.attempt_fence=NEW.sealing_attempt_fence AND a.job_attempt_id=NEW.sealing_job_attempt_id
   AND a.claimed_at<=NEW.sealed_at AND a.lease_expires_at>NEW.sealed_at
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
  WHERE k.job_id=NEW.job_id AND s.ordinal=NEW.ordinal AND NEW.ordinal<k.member_count
   AND sealer.claimed_at<=k.sealed_at AND sealer.lease_expires_at>k.sealed_at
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
-- A sealed job remains running until cleanup. The legacy change triggers retain their scope.
CREATE TRIGGER knowledge_result_publish AFTER INSERT ON knowledge_results
BEGIN INSERT INTO analytics_change_requests VALUES(NEW.creator_account_id,'message',NEW.message_id,2,0); END;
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
CREATE TRIGGER knowledge_meter_seal_insert AFTER INSERT ON knowledge_seals
BEGIN INSERT INTO knowledge_delta VALUES(0,0,0,length(NEW.spec_z)); END;
CREATE TRIGGER knowledge_meter_seal_delete AFTER DELETE ON knowledge_seals
BEGIN INSERT INTO knowledge_delta VALUES(0,0,0,-length(OLD.spec_z)); END;
CREATE TRIGGER knowledge_meter_result_insert AFTER INSERT ON knowledge_results
BEGIN INSERT INTO knowledge_delta VALUES(0,0,0,length(NEW.payload)); END;
CREATE TRIGGER knowledge_meter_result_delete AFTER DELETE ON knowledge_results
BEGIN INSERT INTO knowledge_delta VALUES(0,0,0,-length(OLD.payload)); END;
