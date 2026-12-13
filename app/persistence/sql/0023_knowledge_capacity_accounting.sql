-- Capacity values follow contributor writes in the same store transaction.
CREATE TABLE canonical_capacity (
 name TEXT PRIMARY KEY CHECK(name IN ('job_rows','storage_units')),
 value INTEGER NOT NULL CHECK(typeof(value)='integer' AND value>=0),
 audit_failed INTEGER NOT NULL DEFAULT 0 CHECK(audit_failed IN (0,1))
) WITHOUT ROWID;

INSERT INTO canonical_capacity(name,value) VALUES('job_rows',(SELECT count(*) FROM knowledge_jobs));
INSERT INTO canonical_capacity(name,value)
SELECT 'storage_units',COALESCE(sum(units),0) FROM (
 SELECT sum(
  CASE WHEN typeof(spec)='integer' THEN 8 ELSE COALESCE(length(spec),0) END
  + CASE WHEN typeof(profile)='integer' THEN 8 ELSE COALESCE(length(profile),0) END) AS units FROM knowledge_jobs
 UNION ALL
 SELECT sum(
  CASE WHEN typeof(document)='integer' THEN 8 ELSE COALESCE(length(document),0) END) AS units FROM knowledge_sources
 UNION ALL
 SELECT sum(
  CASE WHEN typeof(document)='integer' THEN 8 ELSE COALESCE(length(document),0) END) AS units FROM knowledge_members
 UNION ALL
 SELECT sum(
  CASE WHEN typeof(meaning)='integer' THEN 8 ELSE COALESCE(length(meaning),0) END
  + CASE WHEN typeof(context)='integer' THEN 8 ELSE COALESCE(length(context),0) END) AS units FROM text_analysis_enrollments
 UNION ALL
 SELECT sum(
  CASE WHEN typeof(context)='integer' THEN 8 ELSE COALESCE(length(context),0) END
  + CASE WHEN typeof(confirmation)='integer' THEN 8 ELSE COALESCE(length(confirmation),0) END
  + CASE WHEN typeof(preview_selection_policy)='integer' THEN 8 ELSE COALESCE(length(preview_selection_policy),0) END) AS units FROM text_analysis_intents
 UNION ALL
 SELECT sum(
  CASE WHEN typeof(document)='integer' THEN 8 ELSE COALESCE(length(document),0) END) AS units FROM text_analysis_preview_outputs
 UNION ALL
 SELECT sum(
  CASE WHEN typeof(enrollment_id)='integer' THEN 8 ELSE COALESCE(length(enrollment_id),0) END
  + CASE WHEN typeof(profile)='integer' THEN 8 ELSE COALESCE(length(profile),0) END
  + CASE WHEN typeof(profile_bytes_sha256)='integer' THEN 8 ELSE COALESCE(length(profile_bytes_sha256),0) END
  + CASE WHEN typeof(identity)='integer' THEN 8 ELSE COALESCE(length(identity),0) END
  + CASE WHEN typeof(identity_sha256)='integer' THEN 8 ELSE COALESCE(length(identity_sha256),0) END
  + CASE WHEN typeof(capsule_sha256)='integer' THEN 8 ELSE COALESCE(length(capsule_sha256),0) END) AS units FROM text_analysis_enrollment_capsules
 UNION ALL
 SELECT sum(
  CASE WHEN typeof(installation_id)='integer' THEN 8 ELSE COALESCE(length(installation_id),0) END
  + CASE WHEN typeof(creator_account_id)='integer' THEN 8 ELSE COALESCE(length(creator_account_id),0) END
  + CASE WHEN typeof(principal_id)='integer' THEN 8 ELSE COALESCE(length(principal_id),0) END
  + CASE WHEN typeof(mode_version)='integer' THEN 8 ELSE COALESCE(length(mode_version),0) END
  + CASE WHEN typeof(enrollment_id)='integer' THEN 8 ELSE COALESCE(length(enrollment_id),0) END) AS units FROM text_analysis_account_current
 UNION ALL
 SELECT sum(
  CASE WHEN typeof(installation_id)='integer' THEN 8 ELSE COALESCE(length(installation_id),0) END
  + CASE WHEN typeof(command_key)='integer' THEN 8 ELSE COALESCE(length(command_key),0) END
  + CASE WHEN typeof(creator_account_id)='integer' THEN 8 ELSE COALESCE(length(creator_account_id),0) END
  + CASE WHEN typeof(principal_id)='integer' THEN 8 ELSE COALESCE(length(principal_id),0) END
  + CASE WHEN typeof(meaning)='integer' THEN 8 ELSE COALESCE(length(meaning),0) END
  + CASE WHEN typeof(meaning_sha256)='integer' THEN 8 ELSE COALESCE(length(meaning_sha256),0) END
  + CASE WHEN typeof(receipt)='integer' THEN 8 ELSE COALESCE(length(receipt),0) END) AS units FROM text_analysis_enrollment_commands
 UNION ALL
 SELECT sum(
  CASE WHEN typeof(job_id)='integer' THEN 8 ELSE COALESCE(length(job_id),0) END
  + CASE WHEN typeof(request)='integer' THEN 8 ELSE COALESCE(length(request),0) END
  + CASE WHEN typeof(request_sha256)='integer' THEN 8 ELSE COALESCE(length(request_sha256),0) END) AS units FROM text_analysis_preview_requests
 UNION ALL
 SELECT sum(
  CASE WHEN typeof(job_id)='integer' THEN 8 ELSE COALESCE(length(job_id),0) END
  + CASE WHEN typeof(document)='integer' THEN 8 ELSE COALESCE(length(document),0) END
  + CASE WHEN typeof(document_sha256)='integer' THEN 8 ELSE COALESCE(length(document_sha256),0) END) AS units FROM text_analysis_preview_capsules
 UNION ALL
 SELECT sum(
  CASE WHEN typeof(singleton)='integer' THEN 8 ELSE COALESCE(length(singleton),0) END
  + CASE WHEN typeof(auth_store_id)='integer' THEN 8 ELSE COALESCE(length(auth_store_id),0) END
  + CASE WHEN typeof(canonical_store_id)='integer' THEN 8 ELSE COALESCE(length(canonical_store_id),0) END
  + CASE WHEN typeof(installation_id)='integer' THEN 8 ELSE COALESCE(length(installation_id),0) END
  + CASE WHEN typeof(incarnation)='integer' THEN 8 ELSE COALESCE(length(incarnation),0) END
  + CASE WHEN typeof(valid)='integer' THEN 8 ELSE COALESCE(length(valid),0) END) AS units FROM authoritative_pair
 UNION ALL
 SELECT sum(
  CASE WHEN typeof(installation_id)='integer' THEN 8 ELSE COALESCE(length(installation_id),0) END
  + CASE WHEN typeof(organization_id)='integer' THEN 8 ELSE COALESCE(length(organization_id),0) END
  + CASE WHEN typeof(creator_account_id)='integer' THEN 8 ELSE COALESCE(length(creator_account_id),0) END
  + CASE WHEN typeof(principal_id)='integer' THEN 8 ELSE COALESCE(length(principal_id),0) END
  + CASE WHEN typeof(kind)='integer' THEN 8 ELSE COALESCE(length(kind),0) END
  + CASE WHEN typeof(intent_key)='integer' THEN 8 ELSE COALESCE(length(intent_key),0) END
  + CASE WHEN typeof(body)='integer' THEN 8 ELSE COALESCE(length(body),0) END
  + CASE WHEN typeof(body_sha256)='integer' THEN 8 ELSE COALESCE(length(body_sha256),0) END
  + CASE WHEN typeof(retained_at)='integer' THEN 8 ELSE COALESCE(length(retained_at),0) END) AS units FROM text_analysis_client_intents
);

CREATE TRIGGER canonical_capacity_no_delete BEFORE DELETE ON canonical_capacity
BEGIN
 SELECT RAISE(ABORT,'capacity_value_invalid');
END;

CREATE TRIGGER canonical_capacity_no_replace BEFORE INSERT ON canonical_capacity
WHEN EXISTS(SELECT 1 FROM canonical_capacity WHERE name=NEW.name)
BEGIN
 SELECT RAISE(ABORT,'capacity_value_invalid');
END;

CREATE TRIGGER canonical_capacity_no_rename BEFORE UPDATE OF name ON canonical_capacity
BEGIN
 SELECT RAISE(ABORT,'capacity_value_invalid');
END;

CREATE VIEW canonical_capacity_delta AS SELECT NULL AS name,NULL AS amount WHERE 0;
CREATE TRIGGER canonical_capacity_apply INSTEAD OF INSERT ON canonical_capacity_delta
BEGIN
 UPDATE canonical_capacity SET value=value+NEW.amount
  WHERE name=NEW.name AND typeof(value)='integer' AND value>=0 AND typeof(NEW.amount)='integer'
    AND typeof(value+NEW.amount)='integer' AND value+NEW.amount>=0;
 SELECT CASE WHEN changes()<>1 THEN RAISE(ABORT,'capacity_value_invalid') END;
END;

CREATE TRIGGER canonical_capacity_knowledge_jobs_insert AFTER INSERT ON knowledge_jobs
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('job_rows',1),
  ('storage_units',
   CASE WHEN typeof(NEW.spec)='integer' THEN 8 ELSE COALESCE(length(NEW.spec),0) END
   + CASE WHEN typeof(NEW.profile)='integer' THEN 8 ELSE COALESCE(length(NEW.profile),0) END);
END;

CREATE TRIGGER canonical_capacity_knowledge_jobs_delete AFTER DELETE ON knowledge_jobs
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('job_rows',-1),
  ('storage_units',
   - CASE WHEN typeof(OLD.spec)='integer' THEN 8 ELSE COALESCE(length(OLD.spec),0) END
   - CASE WHEN typeof(OLD.profile)='integer' THEN 8 ELSE COALESCE(length(OLD.profile),0) END);
END;

CREATE TRIGGER canonical_capacity_knowledge_jobs_update AFTER UPDATE OF spec,profile ON knowledge_jobs
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.spec)='integer' THEN 8 ELSE COALESCE(length(NEW.spec),0) END
   + CASE WHEN typeof(NEW.profile)='integer' THEN 8 ELSE COALESCE(length(NEW.profile),0) END
   - CASE WHEN typeof(OLD.spec)='integer' THEN 8 ELSE COALESCE(length(OLD.spec),0) END
   - CASE WHEN typeof(OLD.profile)='integer' THEN 8 ELSE COALESCE(length(OLD.profile),0) END);
END;

CREATE TRIGGER canonical_capacity_knowledge_sources_insert AFTER INSERT ON knowledge_sources
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.document)='integer' THEN 8 ELSE COALESCE(length(NEW.document),0) END);
END;

CREATE TRIGGER canonical_capacity_knowledge_sources_delete AFTER DELETE ON knowledge_sources
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   - CASE WHEN typeof(OLD.document)='integer' THEN 8 ELSE COALESCE(length(OLD.document),0) END);
END;

CREATE TRIGGER canonical_capacity_knowledge_sources_update AFTER UPDATE OF document ON knowledge_sources
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.document)='integer' THEN 8 ELSE COALESCE(length(NEW.document),0) END
   - CASE WHEN typeof(OLD.document)='integer' THEN 8 ELSE COALESCE(length(OLD.document),0) END);
END;

CREATE TRIGGER canonical_capacity_knowledge_members_insert AFTER INSERT ON knowledge_members
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.document)='integer' THEN 8 ELSE COALESCE(length(NEW.document),0) END);
END;

CREATE TRIGGER canonical_capacity_knowledge_members_delete AFTER DELETE ON knowledge_members
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   - CASE WHEN typeof(OLD.document)='integer' THEN 8 ELSE COALESCE(length(OLD.document),0) END);
END;

CREATE TRIGGER canonical_capacity_knowledge_members_update AFTER UPDATE OF document ON knowledge_members
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.document)='integer' THEN 8 ELSE COALESCE(length(NEW.document),0) END
   - CASE WHEN typeof(OLD.document)='integer' THEN 8 ELSE COALESCE(length(OLD.document),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_enrollments_insert AFTER INSERT ON text_analysis_enrollments
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.meaning)='integer' THEN 8 ELSE COALESCE(length(NEW.meaning),0) END
   + CASE WHEN typeof(NEW.context)='integer' THEN 8 ELSE COALESCE(length(NEW.context),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_enrollments_delete AFTER DELETE ON text_analysis_enrollments
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   - CASE WHEN typeof(OLD.meaning)='integer' THEN 8 ELSE COALESCE(length(OLD.meaning),0) END
   - CASE WHEN typeof(OLD.context)='integer' THEN 8 ELSE COALESCE(length(OLD.context),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_enrollments_update AFTER UPDATE OF meaning,context ON text_analysis_enrollments
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.meaning)='integer' THEN 8 ELSE COALESCE(length(NEW.meaning),0) END
   + CASE WHEN typeof(NEW.context)='integer' THEN 8 ELSE COALESCE(length(NEW.context),0) END
   - CASE WHEN typeof(OLD.meaning)='integer' THEN 8 ELSE COALESCE(length(OLD.meaning),0) END
   - CASE WHEN typeof(OLD.context)='integer' THEN 8 ELSE COALESCE(length(OLD.context),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_intents_insert AFTER INSERT ON text_analysis_intents
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.context)='integer' THEN 8 ELSE COALESCE(length(NEW.context),0) END
   + CASE WHEN typeof(NEW.confirmation)='integer' THEN 8 ELSE COALESCE(length(NEW.confirmation),0) END
   + CASE WHEN typeof(NEW.preview_selection_policy)='integer' THEN 8 ELSE COALESCE(length(NEW.preview_selection_policy),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_intents_delete AFTER DELETE ON text_analysis_intents
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   - CASE WHEN typeof(OLD.context)='integer' THEN 8 ELSE COALESCE(length(OLD.context),0) END
   - CASE WHEN typeof(OLD.confirmation)='integer' THEN 8 ELSE COALESCE(length(OLD.confirmation),0) END
   - CASE WHEN typeof(OLD.preview_selection_policy)='integer' THEN 8 ELSE COALESCE(length(OLD.preview_selection_policy),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_intents_update AFTER UPDATE OF context,confirmation,preview_selection_policy ON text_analysis_intents
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.context)='integer' THEN 8 ELSE COALESCE(length(NEW.context),0) END
   + CASE WHEN typeof(NEW.confirmation)='integer' THEN 8 ELSE COALESCE(length(NEW.confirmation),0) END
   + CASE WHEN typeof(NEW.preview_selection_policy)='integer' THEN 8 ELSE COALESCE(length(NEW.preview_selection_policy),0) END
   - CASE WHEN typeof(OLD.context)='integer' THEN 8 ELSE COALESCE(length(OLD.context),0) END
   - CASE WHEN typeof(OLD.confirmation)='integer' THEN 8 ELSE COALESCE(length(OLD.confirmation),0) END
   - CASE WHEN typeof(OLD.preview_selection_policy)='integer' THEN 8 ELSE COALESCE(length(OLD.preview_selection_policy),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_preview_outputs_insert AFTER INSERT ON text_analysis_preview_outputs
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.document)='integer' THEN 8 ELSE COALESCE(length(NEW.document),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_preview_outputs_delete AFTER DELETE ON text_analysis_preview_outputs
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   - CASE WHEN typeof(OLD.document)='integer' THEN 8 ELSE COALESCE(length(OLD.document),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_preview_outputs_update AFTER UPDATE OF document ON text_analysis_preview_outputs
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.document)='integer' THEN 8 ELSE COALESCE(length(NEW.document),0) END
   - CASE WHEN typeof(OLD.document)='integer' THEN 8 ELSE COALESCE(length(OLD.document),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_enrollment_capsules_insert AFTER INSERT ON text_analysis_enrollment_capsules
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.enrollment_id)='integer' THEN 8 ELSE COALESCE(length(NEW.enrollment_id),0) END
   + CASE WHEN typeof(NEW.profile)='integer' THEN 8 ELSE COALESCE(length(NEW.profile),0) END
   + CASE WHEN typeof(NEW.profile_bytes_sha256)='integer' THEN 8 ELSE COALESCE(length(NEW.profile_bytes_sha256),0) END
   + CASE WHEN typeof(NEW.identity)='integer' THEN 8 ELSE COALESCE(length(NEW.identity),0) END
   + CASE WHEN typeof(NEW.identity_sha256)='integer' THEN 8 ELSE COALESCE(length(NEW.identity_sha256),0) END
   + CASE WHEN typeof(NEW.capsule_sha256)='integer' THEN 8 ELSE COALESCE(length(NEW.capsule_sha256),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_enrollment_capsules_delete AFTER DELETE ON text_analysis_enrollment_capsules
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   - CASE WHEN typeof(OLD.enrollment_id)='integer' THEN 8 ELSE COALESCE(length(OLD.enrollment_id),0) END
   - CASE WHEN typeof(OLD.profile)='integer' THEN 8 ELSE COALESCE(length(OLD.profile),0) END
   - CASE WHEN typeof(OLD.profile_bytes_sha256)='integer' THEN 8 ELSE COALESCE(length(OLD.profile_bytes_sha256),0) END
   - CASE WHEN typeof(OLD.identity)='integer' THEN 8 ELSE COALESCE(length(OLD.identity),0) END
   - CASE WHEN typeof(OLD.identity_sha256)='integer' THEN 8 ELSE COALESCE(length(OLD.identity_sha256),0) END
   - CASE WHEN typeof(OLD.capsule_sha256)='integer' THEN 8 ELSE COALESCE(length(OLD.capsule_sha256),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_enrollment_capsules_update AFTER UPDATE OF enrollment_id,profile,profile_bytes_sha256,identity,identity_sha256,capsule_sha256 ON text_analysis_enrollment_capsules
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.enrollment_id)='integer' THEN 8 ELSE COALESCE(length(NEW.enrollment_id),0) END
   + CASE WHEN typeof(NEW.profile)='integer' THEN 8 ELSE COALESCE(length(NEW.profile),0) END
   + CASE WHEN typeof(NEW.profile_bytes_sha256)='integer' THEN 8 ELSE COALESCE(length(NEW.profile_bytes_sha256),0) END
   + CASE WHEN typeof(NEW.identity)='integer' THEN 8 ELSE COALESCE(length(NEW.identity),0) END
   + CASE WHEN typeof(NEW.identity_sha256)='integer' THEN 8 ELSE COALESCE(length(NEW.identity_sha256),0) END
   + CASE WHEN typeof(NEW.capsule_sha256)='integer' THEN 8 ELSE COALESCE(length(NEW.capsule_sha256),0) END
   - CASE WHEN typeof(OLD.enrollment_id)='integer' THEN 8 ELSE COALESCE(length(OLD.enrollment_id),0) END
   - CASE WHEN typeof(OLD.profile)='integer' THEN 8 ELSE COALESCE(length(OLD.profile),0) END
   - CASE WHEN typeof(OLD.profile_bytes_sha256)='integer' THEN 8 ELSE COALESCE(length(OLD.profile_bytes_sha256),0) END
   - CASE WHEN typeof(OLD.identity)='integer' THEN 8 ELSE COALESCE(length(OLD.identity),0) END
   - CASE WHEN typeof(OLD.identity_sha256)='integer' THEN 8 ELSE COALESCE(length(OLD.identity_sha256),0) END
   - CASE WHEN typeof(OLD.capsule_sha256)='integer' THEN 8 ELSE COALESCE(length(OLD.capsule_sha256),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_account_current_insert AFTER INSERT ON text_analysis_account_current
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.installation_id)='integer' THEN 8 ELSE COALESCE(length(NEW.installation_id),0) END
   + CASE WHEN typeof(NEW.creator_account_id)='integer' THEN 8 ELSE COALESCE(length(NEW.creator_account_id),0) END
   + CASE WHEN typeof(NEW.principal_id)='integer' THEN 8 ELSE COALESCE(length(NEW.principal_id),0) END
   + CASE WHEN typeof(NEW.mode_version)='integer' THEN 8 ELSE COALESCE(length(NEW.mode_version),0) END
   + CASE WHEN typeof(NEW.enrollment_id)='integer' THEN 8 ELSE COALESCE(length(NEW.enrollment_id),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_account_current_delete AFTER DELETE ON text_analysis_account_current
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   - CASE WHEN typeof(OLD.installation_id)='integer' THEN 8 ELSE COALESCE(length(OLD.installation_id),0) END
   - CASE WHEN typeof(OLD.creator_account_id)='integer' THEN 8 ELSE COALESCE(length(OLD.creator_account_id),0) END
   - CASE WHEN typeof(OLD.principal_id)='integer' THEN 8 ELSE COALESCE(length(OLD.principal_id),0) END
   - CASE WHEN typeof(OLD.mode_version)='integer' THEN 8 ELSE COALESCE(length(OLD.mode_version),0) END
   - CASE WHEN typeof(OLD.enrollment_id)='integer' THEN 8 ELSE COALESCE(length(OLD.enrollment_id),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_account_current_update AFTER UPDATE OF installation_id,creator_account_id,principal_id,mode_version,enrollment_id ON text_analysis_account_current
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.installation_id)='integer' THEN 8 ELSE COALESCE(length(NEW.installation_id),0) END
   + CASE WHEN typeof(NEW.creator_account_id)='integer' THEN 8 ELSE COALESCE(length(NEW.creator_account_id),0) END
   + CASE WHEN typeof(NEW.principal_id)='integer' THEN 8 ELSE COALESCE(length(NEW.principal_id),0) END
   + CASE WHEN typeof(NEW.mode_version)='integer' THEN 8 ELSE COALESCE(length(NEW.mode_version),0) END
   + CASE WHEN typeof(NEW.enrollment_id)='integer' THEN 8 ELSE COALESCE(length(NEW.enrollment_id),0) END
   - CASE WHEN typeof(OLD.installation_id)='integer' THEN 8 ELSE COALESCE(length(OLD.installation_id),0) END
   - CASE WHEN typeof(OLD.creator_account_id)='integer' THEN 8 ELSE COALESCE(length(OLD.creator_account_id),0) END
   - CASE WHEN typeof(OLD.principal_id)='integer' THEN 8 ELSE COALESCE(length(OLD.principal_id),0) END
   - CASE WHEN typeof(OLD.mode_version)='integer' THEN 8 ELSE COALESCE(length(OLD.mode_version),0) END
   - CASE WHEN typeof(OLD.enrollment_id)='integer' THEN 8 ELSE COALESCE(length(OLD.enrollment_id),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_enrollment_commands_insert AFTER INSERT ON text_analysis_enrollment_commands
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.installation_id)='integer' THEN 8 ELSE COALESCE(length(NEW.installation_id),0) END
   + CASE WHEN typeof(NEW.command_key)='integer' THEN 8 ELSE COALESCE(length(NEW.command_key),0) END
   + CASE WHEN typeof(NEW.creator_account_id)='integer' THEN 8 ELSE COALESCE(length(NEW.creator_account_id),0) END
   + CASE WHEN typeof(NEW.principal_id)='integer' THEN 8 ELSE COALESCE(length(NEW.principal_id),0) END
   + CASE WHEN typeof(NEW.meaning)='integer' THEN 8 ELSE COALESCE(length(NEW.meaning),0) END
   + CASE WHEN typeof(NEW.meaning_sha256)='integer' THEN 8 ELSE COALESCE(length(NEW.meaning_sha256),0) END
   + CASE WHEN typeof(NEW.receipt)='integer' THEN 8 ELSE COALESCE(length(NEW.receipt),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_enrollment_commands_delete AFTER DELETE ON text_analysis_enrollment_commands
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   - CASE WHEN typeof(OLD.installation_id)='integer' THEN 8 ELSE COALESCE(length(OLD.installation_id),0) END
   - CASE WHEN typeof(OLD.command_key)='integer' THEN 8 ELSE COALESCE(length(OLD.command_key),0) END
   - CASE WHEN typeof(OLD.creator_account_id)='integer' THEN 8 ELSE COALESCE(length(OLD.creator_account_id),0) END
   - CASE WHEN typeof(OLD.principal_id)='integer' THEN 8 ELSE COALESCE(length(OLD.principal_id),0) END
   - CASE WHEN typeof(OLD.meaning)='integer' THEN 8 ELSE COALESCE(length(OLD.meaning),0) END
   - CASE WHEN typeof(OLD.meaning_sha256)='integer' THEN 8 ELSE COALESCE(length(OLD.meaning_sha256),0) END
   - CASE WHEN typeof(OLD.receipt)='integer' THEN 8 ELSE COALESCE(length(OLD.receipt),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_enrollment_commands_update AFTER UPDATE OF installation_id,command_key,creator_account_id,principal_id,meaning,meaning_sha256,receipt ON text_analysis_enrollment_commands
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.installation_id)='integer' THEN 8 ELSE COALESCE(length(NEW.installation_id),0) END
   + CASE WHEN typeof(NEW.command_key)='integer' THEN 8 ELSE COALESCE(length(NEW.command_key),0) END
   + CASE WHEN typeof(NEW.creator_account_id)='integer' THEN 8 ELSE COALESCE(length(NEW.creator_account_id),0) END
   + CASE WHEN typeof(NEW.principal_id)='integer' THEN 8 ELSE COALESCE(length(NEW.principal_id),0) END
   + CASE WHEN typeof(NEW.meaning)='integer' THEN 8 ELSE COALESCE(length(NEW.meaning),0) END
   + CASE WHEN typeof(NEW.meaning_sha256)='integer' THEN 8 ELSE COALESCE(length(NEW.meaning_sha256),0) END
   + CASE WHEN typeof(NEW.receipt)='integer' THEN 8 ELSE COALESCE(length(NEW.receipt),0) END
   - CASE WHEN typeof(OLD.installation_id)='integer' THEN 8 ELSE COALESCE(length(OLD.installation_id),0) END
   - CASE WHEN typeof(OLD.command_key)='integer' THEN 8 ELSE COALESCE(length(OLD.command_key),0) END
   - CASE WHEN typeof(OLD.creator_account_id)='integer' THEN 8 ELSE COALESCE(length(OLD.creator_account_id),0) END
   - CASE WHEN typeof(OLD.principal_id)='integer' THEN 8 ELSE COALESCE(length(OLD.principal_id),0) END
   - CASE WHEN typeof(OLD.meaning)='integer' THEN 8 ELSE COALESCE(length(OLD.meaning),0) END
   - CASE WHEN typeof(OLD.meaning_sha256)='integer' THEN 8 ELSE COALESCE(length(OLD.meaning_sha256),0) END
   - CASE WHEN typeof(OLD.receipt)='integer' THEN 8 ELSE COALESCE(length(OLD.receipt),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_preview_requests_insert AFTER INSERT ON text_analysis_preview_requests
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.job_id)='integer' THEN 8 ELSE COALESCE(length(NEW.job_id),0) END
   + CASE WHEN typeof(NEW.request)='integer' THEN 8 ELSE COALESCE(length(NEW.request),0) END
   + CASE WHEN typeof(NEW.request_sha256)='integer' THEN 8 ELSE COALESCE(length(NEW.request_sha256),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_preview_requests_delete AFTER DELETE ON text_analysis_preview_requests
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   - CASE WHEN typeof(OLD.job_id)='integer' THEN 8 ELSE COALESCE(length(OLD.job_id),0) END
   - CASE WHEN typeof(OLD.request)='integer' THEN 8 ELSE COALESCE(length(OLD.request),0) END
   - CASE WHEN typeof(OLD.request_sha256)='integer' THEN 8 ELSE COALESCE(length(OLD.request_sha256),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_preview_requests_update AFTER UPDATE OF job_id,request,request_sha256 ON text_analysis_preview_requests
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.job_id)='integer' THEN 8 ELSE COALESCE(length(NEW.job_id),0) END
   + CASE WHEN typeof(NEW.request)='integer' THEN 8 ELSE COALESCE(length(NEW.request),0) END
   + CASE WHEN typeof(NEW.request_sha256)='integer' THEN 8 ELSE COALESCE(length(NEW.request_sha256),0) END
   - CASE WHEN typeof(OLD.job_id)='integer' THEN 8 ELSE COALESCE(length(OLD.job_id),0) END
   - CASE WHEN typeof(OLD.request)='integer' THEN 8 ELSE COALESCE(length(OLD.request),0) END
   - CASE WHEN typeof(OLD.request_sha256)='integer' THEN 8 ELSE COALESCE(length(OLD.request_sha256),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_preview_capsules_insert AFTER INSERT ON text_analysis_preview_capsules
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.job_id)='integer' THEN 8 ELSE COALESCE(length(NEW.job_id),0) END
   + CASE WHEN typeof(NEW.document)='integer' THEN 8 ELSE COALESCE(length(NEW.document),0) END
   + CASE WHEN typeof(NEW.document_sha256)='integer' THEN 8 ELSE COALESCE(length(NEW.document_sha256),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_preview_capsules_delete AFTER DELETE ON text_analysis_preview_capsules
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   - CASE WHEN typeof(OLD.job_id)='integer' THEN 8 ELSE COALESCE(length(OLD.job_id),0) END
   - CASE WHEN typeof(OLD.document)='integer' THEN 8 ELSE COALESCE(length(OLD.document),0) END
   - CASE WHEN typeof(OLD.document_sha256)='integer' THEN 8 ELSE COALESCE(length(OLD.document_sha256),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_preview_capsules_update AFTER UPDATE OF job_id,document,document_sha256 ON text_analysis_preview_capsules
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.job_id)='integer' THEN 8 ELSE COALESCE(length(NEW.job_id),0) END
   + CASE WHEN typeof(NEW.document)='integer' THEN 8 ELSE COALESCE(length(NEW.document),0) END
   + CASE WHEN typeof(NEW.document_sha256)='integer' THEN 8 ELSE COALESCE(length(NEW.document_sha256),0) END
   - CASE WHEN typeof(OLD.job_id)='integer' THEN 8 ELSE COALESCE(length(OLD.job_id),0) END
   - CASE WHEN typeof(OLD.document)='integer' THEN 8 ELSE COALESCE(length(OLD.document),0) END
   - CASE WHEN typeof(OLD.document_sha256)='integer' THEN 8 ELSE COALESCE(length(OLD.document_sha256),0) END);
END;

CREATE TRIGGER canonical_capacity_authoritative_pair_insert AFTER INSERT ON authoritative_pair
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.singleton)='integer' THEN 8 ELSE COALESCE(length(NEW.singleton),0) END
   + CASE WHEN typeof(NEW.auth_store_id)='integer' THEN 8 ELSE COALESCE(length(NEW.auth_store_id),0) END
   + CASE WHEN typeof(NEW.canonical_store_id)='integer' THEN 8 ELSE COALESCE(length(NEW.canonical_store_id),0) END
   + CASE WHEN typeof(NEW.installation_id)='integer' THEN 8 ELSE COALESCE(length(NEW.installation_id),0) END
   + CASE WHEN typeof(NEW.incarnation)='integer' THEN 8 ELSE COALESCE(length(NEW.incarnation),0) END
   + CASE WHEN typeof(NEW.valid)='integer' THEN 8 ELSE COALESCE(length(NEW.valid),0) END);
END;

CREATE TRIGGER canonical_capacity_authoritative_pair_delete AFTER DELETE ON authoritative_pair
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   - CASE WHEN typeof(OLD.singleton)='integer' THEN 8 ELSE COALESCE(length(OLD.singleton),0) END
   - CASE WHEN typeof(OLD.auth_store_id)='integer' THEN 8 ELSE COALESCE(length(OLD.auth_store_id),0) END
   - CASE WHEN typeof(OLD.canonical_store_id)='integer' THEN 8 ELSE COALESCE(length(OLD.canonical_store_id),0) END
   - CASE WHEN typeof(OLD.installation_id)='integer' THEN 8 ELSE COALESCE(length(OLD.installation_id),0) END
   - CASE WHEN typeof(OLD.incarnation)='integer' THEN 8 ELSE COALESCE(length(OLD.incarnation),0) END
   - CASE WHEN typeof(OLD.valid)='integer' THEN 8 ELSE COALESCE(length(OLD.valid),0) END);
END;

CREATE TRIGGER canonical_capacity_authoritative_pair_update AFTER UPDATE OF singleton,auth_store_id,canonical_store_id,installation_id,incarnation,valid ON authoritative_pair
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.singleton)='integer' THEN 8 ELSE COALESCE(length(NEW.singleton),0) END
   + CASE WHEN typeof(NEW.auth_store_id)='integer' THEN 8 ELSE COALESCE(length(NEW.auth_store_id),0) END
   + CASE WHEN typeof(NEW.canonical_store_id)='integer' THEN 8 ELSE COALESCE(length(NEW.canonical_store_id),0) END
   + CASE WHEN typeof(NEW.installation_id)='integer' THEN 8 ELSE COALESCE(length(NEW.installation_id),0) END
   + CASE WHEN typeof(NEW.incarnation)='integer' THEN 8 ELSE COALESCE(length(NEW.incarnation),0) END
   + CASE WHEN typeof(NEW.valid)='integer' THEN 8 ELSE COALESCE(length(NEW.valid),0) END
   - CASE WHEN typeof(OLD.singleton)='integer' THEN 8 ELSE COALESCE(length(OLD.singleton),0) END
   - CASE WHEN typeof(OLD.auth_store_id)='integer' THEN 8 ELSE COALESCE(length(OLD.auth_store_id),0) END
   - CASE WHEN typeof(OLD.canonical_store_id)='integer' THEN 8 ELSE COALESCE(length(OLD.canonical_store_id),0) END
   - CASE WHEN typeof(OLD.installation_id)='integer' THEN 8 ELSE COALESCE(length(OLD.installation_id),0) END
   - CASE WHEN typeof(OLD.incarnation)='integer' THEN 8 ELSE COALESCE(length(OLD.incarnation),0) END
   - CASE WHEN typeof(OLD.valid)='integer' THEN 8 ELSE COALESCE(length(OLD.valid),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_client_intents_insert AFTER INSERT ON text_analysis_client_intents
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.installation_id)='integer' THEN 8 ELSE COALESCE(length(NEW.installation_id),0) END
   + CASE WHEN typeof(NEW.organization_id)='integer' THEN 8 ELSE COALESCE(length(NEW.organization_id),0) END
   + CASE WHEN typeof(NEW.creator_account_id)='integer' THEN 8 ELSE COALESCE(length(NEW.creator_account_id),0) END
   + CASE WHEN typeof(NEW.principal_id)='integer' THEN 8 ELSE COALESCE(length(NEW.principal_id),0) END
   + CASE WHEN typeof(NEW.kind)='integer' THEN 8 ELSE COALESCE(length(NEW.kind),0) END
   + CASE WHEN typeof(NEW.intent_key)='integer' THEN 8 ELSE COALESCE(length(NEW.intent_key),0) END
   + CASE WHEN typeof(NEW.body)='integer' THEN 8 ELSE COALESCE(length(NEW.body),0) END
   + CASE WHEN typeof(NEW.body_sha256)='integer' THEN 8 ELSE COALESCE(length(NEW.body_sha256),0) END
   + CASE WHEN typeof(NEW.retained_at)='integer' THEN 8 ELSE COALESCE(length(NEW.retained_at),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_client_intents_delete AFTER DELETE ON text_analysis_client_intents
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   - CASE WHEN typeof(OLD.installation_id)='integer' THEN 8 ELSE COALESCE(length(OLD.installation_id),0) END
   - CASE WHEN typeof(OLD.organization_id)='integer' THEN 8 ELSE COALESCE(length(OLD.organization_id),0) END
   - CASE WHEN typeof(OLD.creator_account_id)='integer' THEN 8 ELSE COALESCE(length(OLD.creator_account_id),0) END
   - CASE WHEN typeof(OLD.principal_id)='integer' THEN 8 ELSE COALESCE(length(OLD.principal_id),0) END
   - CASE WHEN typeof(OLD.kind)='integer' THEN 8 ELSE COALESCE(length(OLD.kind),0) END
   - CASE WHEN typeof(OLD.intent_key)='integer' THEN 8 ELSE COALESCE(length(OLD.intent_key),0) END
   - CASE WHEN typeof(OLD.body)='integer' THEN 8 ELSE COALESCE(length(OLD.body),0) END
   - CASE WHEN typeof(OLD.body_sha256)='integer' THEN 8 ELSE COALESCE(length(OLD.body_sha256),0) END
   - CASE WHEN typeof(OLD.retained_at)='integer' THEN 8 ELSE COALESCE(length(OLD.retained_at),0) END);
END;

CREATE TRIGGER canonical_capacity_text_analysis_client_intents_update AFTER UPDATE OF installation_id,organization_id,creator_account_id,principal_id,kind,intent_key,body,body_sha256,retained_at ON text_analysis_client_intents
BEGIN
 INSERT INTO canonical_capacity_delta VALUES
  ('storage_units',
   CASE WHEN typeof(NEW.installation_id)='integer' THEN 8 ELSE COALESCE(length(NEW.installation_id),0) END
   + CASE WHEN typeof(NEW.organization_id)='integer' THEN 8 ELSE COALESCE(length(NEW.organization_id),0) END
   + CASE WHEN typeof(NEW.creator_account_id)='integer' THEN 8 ELSE COALESCE(length(NEW.creator_account_id),0) END
   + CASE WHEN typeof(NEW.principal_id)='integer' THEN 8 ELSE COALESCE(length(NEW.principal_id),0) END
   + CASE WHEN typeof(NEW.kind)='integer' THEN 8 ELSE COALESCE(length(NEW.kind),0) END
   + CASE WHEN typeof(NEW.intent_key)='integer' THEN 8 ELSE COALESCE(length(NEW.intent_key),0) END
   + CASE WHEN typeof(NEW.body)='integer' THEN 8 ELSE COALESCE(length(NEW.body),0) END
   + CASE WHEN typeof(NEW.body_sha256)='integer' THEN 8 ELSE COALESCE(length(NEW.body_sha256),0) END
   + CASE WHEN typeof(NEW.retained_at)='integer' THEN 8 ELSE COALESCE(length(NEW.retained_at),0) END
   - CASE WHEN typeof(OLD.installation_id)='integer' THEN 8 ELSE COALESCE(length(OLD.installation_id),0) END
   - CASE WHEN typeof(OLD.organization_id)='integer' THEN 8 ELSE COALESCE(length(OLD.organization_id),0) END
   - CASE WHEN typeof(OLD.creator_account_id)='integer' THEN 8 ELSE COALESCE(length(OLD.creator_account_id),0) END
   - CASE WHEN typeof(OLD.principal_id)='integer' THEN 8 ELSE COALESCE(length(OLD.principal_id),0) END
   - CASE WHEN typeof(OLD.kind)='integer' THEN 8 ELSE COALESCE(length(OLD.kind),0) END
   - CASE WHEN typeof(OLD.intent_key)='integer' THEN 8 ELSE COALESCE(length(OLD.intent_key),0) END
   - CASE WHEN typeof(OLD.body)='integer' THEN 8 ELSE COALESCE(length(OLD.body),0) END
   - CASE WHEN typeof(OLD.body_sha256)='integer' THEN 8 ELSE COALESCE(length(OLD.body_sha256),0) END
   - CASE WHEN typeof(OLD.retained_at)='integer' THEN 8 ELSE COALESCE(length(OLD.retained_at),0) END);
END;

CREATE TRIGGER canonical_capacity_knowledge_jobs_no_displacing_insert
BEFORE INSERT ON knowledge_jobs
WHEN EXISTS(SELECT 1 FROM knowledge_jobs WHERE job_id=NEW.job_id)
 OR EXISTS(SELECT 1 FROM knowledge_jobs WHERE installation_id=NEW.installation_id AND request_id=NEW.request_id)
 OR EXISTS(SELECT 1 FROM knowledge_jobs WHERE contribution_id=NEW.contribution_id)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER canonical_capacity_knowledge_sources_no_displacing_insert
BEFORE INSERT ON knowledge_sources
WHEN EXISTS(SELECT 1 FROM knowledge_sources WHERE job_id=NEW.job_id AND ordinal=NEW.ordinal)
 OR EXISTS(SELECT 1 FROM knowledge_sources WHERE job_id=NEW.job_id AND source_ref=NEW.source_ref)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER canonical_capacity_knowledge_members_no_displacing_insert
BEFORE INSERT ON knowledge_members
WHEN EXISTS(SELECT 1 FROM knowledge_members WHERE job_id=NEW.job_id AND ordinal=NEW.ordinal)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER canonical_capacity_text_analysis_enrollments_no_displacing_insert
BEFORE INSERT ON text_analysis_enrollments
WHEN EXISTS(SELECT 1 FROM text_analysis_enrollments WHERE enrollment_id=NEW.enrollment_id)
 OR EXISTS(SELECT 1 FROM text_analysis_enrollments WHERE installation_id=NEW.installation_id AND external_key=NEW.external_key)
 OR (NEW.state IN ('enabled','paused') AND EXISTS(SELECT 1 FROM text_analysis_enrollments WHERE installation_id=NEW.installation_id AND creator_account_id=NEW.creator_account_id AND state IN ('enabled','paused')))
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER canonical_capacity_text_analysis_intents_no_displacing_insert
BEFORE INSERT ON text_analysis_intents
WHEN EXISTS(SELECT 1 FROM text_analysis_intents WHERE job_id=NEW.job_id)
 OR EXISTS(SELECT 1 FROM text_analysis_intents WHERE contribution_id=NEW.contribution_id)
 OR EXISTS(SELECT 1 FROM text_analysis_intents WHERE installation_id=NEW.installation_id AND external_key=NEW.external_key)
 OR EXISTS(SELECT 1 FROM text_analysis_intents WHERE slot_sha256=NEW.slot_sha256)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER canonical_capacity_text_analysis_preview_outputs_no_displacing_insert
BEFORE INSERT ON text_analysis_preview_outputs
WHEN EXISTS(SELECT 1 FROM text_analysis_preview_outputs WHERE contribution_id=NEW.contribution_id)
 OR EXISTS(SELECT 1 FROM text_analysis_preview_outputs WHERE job_id=NEW.job_id)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER canonical_capacity_text_analysis_enrollment_capsules_no_displacing_insert
BEFORE INSERT ON text_analysis_enrollment_capsules
WHEN EXISTS(SELECT 1 FROM text_analysis_enrollment_capsules WHERE enrollment_id=NEW.enrollment_id)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER canonical_capacity_text_analysis_account_current_no_displacing_insert
BEFORE INSERT ON text_analysis_account_current
WHEN EXISTS(SELECT 1 FROM text_analysis_account_current WHERE installation_id=NEW.installation_id AND creator_account_id=NEW.creator_account_id)
 OR EXISTS(SELECT 1 FROM text_analysis_account_current WHERE enrollment_id=NEW.enrollment_id)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER canonical_capacity_text_analysis_enrollment_commands_no_displacing_insert
BEFORE INSERT ON text_analysis_enrollment_commands
WHEN EXISTS(SELECT 1 FROM text_analysis_enrollment_commands WHERE installation_id=NEW.installation_id AND command_key=NEW.command_key)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER canonical_capacity_text_analysis_preview_requests_no_displacing_insert
BEFORE INSERT ON text_analysis_preview_requests
WHEN EXISTS(SELECT 1 FROM text_analysis_preview_requests WHERE job_id=NEW.job_id)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER canonical_capacity_text_analysis_preview_capsules_no_displacing_insert
BEFORE INSERT ON text_analysis_preview_capsules
WHEN EXISTS(SELECT 1 FROM text_analysis_preview_capsules WHERE job_id=NEW.job_id)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER canonical_capacity_authoritative_pair_no_displacing_insert
BEFORE INSERT ON authoritative_pair
WHEN EXISTS(SELECT 1 FROM authoritative_pair WHERE singleton=NEW.singleton)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER canonical_capacity_text_analysis_client_intents_no_displacing_insert
BEFORE INSERT ON text_analysis_client_intents
WHEN EXISTS(SELECT 1 FROM text_analysis_client_intents WHERE installation_id=NEW.installation_id AND kind=NEW.kind AND intent_key=NEW.intent_key)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER canonical_capacity_text_analysis_account_current_no_displacing_update
BEFORE UPDATE OF installation_id,creator_account_id,enrollment_id ON text_analysis_account_current
WHEN ((NEW.installation_id,NEW.creator_account_id) IS NOT (OLD.installation_id,OLD.creator_account_id)
 AND EXISTS(SELECT 1 FROM text_analysis_account_current
  WHERE installation_id=NEW.installation_id AND creator_account_id=NEW.creator_account_id))
 OR (NEW.enrollment_id IS NOT OLD.enrollment_id AND EXISTS(
  SELECT 1 FROM text_analysis_account_current WHERE enrollment_id=NEW.enrollment_id))
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;
