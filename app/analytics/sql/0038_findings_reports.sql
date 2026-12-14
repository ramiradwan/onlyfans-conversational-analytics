-- A live message has one source row, with separate assessment coverage for each declared task.
-- A finding is one exact category occurrence. Only eligible incoming mentions have a phrase ID.
CREATE TABLE nlp_report_state (
 account_ref TEXT PRIMARY KEY,
 publication_id TEXT NOT NULL UNIQUE,
 publication_revision INTEGER NOT NULL CHECK(publication_revision>0),
 canonical_store_id TEXT NOT NULL,
 pair_incarnation TEXT NOT NULL,
 selection_version INTEGER NOT NULL,
 selection_state TEXT NOT NULL CHECK(selection_state IN ('selected','removed','none')),
 enrollment_id TEXT,
 profile_sha256 TEXT,
 cut_at REAL NOT NULL,
 applied_change_revision INTEGER NOT NULL,
 applied_safety_revision INTEGER NOT NULL,
 applied_contribution_revision INTEGER NOT NULL,
 contract TEXT NOT NULL,
 availability TEXT NOT NULL CHECK(availability IN ('available','unavailable')),
 unavailable_reason TEXT,
 complete INTEGER NOT NULL CHECK(complete IN (0,1)),
 earliest_expiry REAL,
 invalid_count INTEGER NOT NULL CHECK(invalid_count>=0),
 selection_installation_id TEXT,
 source_revision INTEGER NOT NULL CHECK(source_revision>=0),
 scan_complete INTEGER NOT NULL CHECK(scan_complete IN (0,1)),
 queue_completion_revision INTEGER CHECK(queue_completion_revision>=0),
 literal_namespace TEXT CHECK(length(literal_namespace)=32),
 CHECK(selection_state!='selected' OR literal_namespace IS NOT NULL)
) WITHOUT ROWID;
CREATE TABLE nlp_report_sources (
 account_ref TEXT NOT NULL,
 message_id TEXT NOT NULL,
 conversation_id TEXT NOT NULL,
 source_ref TEXT NOT NULL,
 source_version TEXT NOT NULL,
 speaker_ref TEXT NOT NULL,
 sent_at REAL NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('record','pending','failed','unsupported','invalid')),
 coverage TEXT CHECK(coverage IN ('complete','partial','pending','failed','unsupported','uncertain')),
 unrepresentable INTEGER NOT NULL DEFAULT 0 CHECK(unrepresentable>=0),
 contribution_id TEXT,
 record_sha256 TEXT,
 valid_until REAL NOT NULL,
 direction TEXT NOT NULL CHECK(direction IN ('inbound','outbound')),
 conversation_ref TEXT NOT NULL,
 participant INTEGER NOT NULL CHECK(participant IN (0,1) AND (participant=0 OR direction='inbound')),
 topic_coverage TEXT CHECK(topic_coverage IN ('complete','partial','pending','failed','unsupported','uncertain')),
 record_bytes INTEGER NOT NULL CHECK(typeof(record_bytes)='integer' AND record_bytes BETWEEN 0 AND 65536
   AND (status='record')=(record_bytes>0)),
 invalid_reason TEXT,
 invalid_scope_revision INTEGER CHECK(invalid_scope_revision>0),
 PRIMARY KEY(account_ref,message_id),
 CHECK(coverage IS NOT NULL OR topic_coverage IS NOT NULL),
 CHECK((status='record')=(contribution_id IS NOT NULL)),
 CHECK((status='record')=(record_sha256 IS NOT NULL)),
 CHECK((status='invalid')=(invalid_reason IS NOT NULL)),
 CHECK((status='invalid')=(invalid_scope_revision IS NOT NULL))
) WITHOUT ROWID;
CREATE INDEX nlp_report_sources_conversation ON nlp_report_sources(account_ref,conversation_id);
CREATE INDEX nlp_report_sources_time ON nlp_report_sources(account_ref,sent_at);
CREATE INDEX nlp_report_sources_expiry ON nlp_report_sources(account_ref,valid_until);
CREATE TABLE nlp_report_findings (
 account_ref TEXT NOT NULL,
 message_id TEXT NOT NULL,
 span_start INTEGER NOT NULL,
 span_end INTEGER NOT NULL,
 category_id TEXT NOT NULL,
 task TEXT NOT NULL CHECK(task IN ('concept_mentions','message_topics')),
 -- Replace escaped backslashes and NULs one-for-one before counting NUL-bearing keys.
 literal_key TEXT CHECK((CASE WHEN instr(literal_key,char(0))=0 THEN length(literal_key)
  ELSE length(json_extract(replace(replace(json_quote(literal_key),'\\','x'),'\u0000','x'),'$'))
  END) BETWEEN 1 AND 256),
 reason TEXT CHECK(reason IN ('empty_key','key_too_long','policy_unavailable','capacity')),
 phrase_id TEXT,
 node_id TEXT CHECK(length(node_id)=64),
 CHECK((node_id IS NULL)=(literal_key IS NULL)),
 PRIMARY KEY(account_ref,message_id,span_start,span_end,category_id),
 FOREIGN KEY(account_ref,message_id) REFERENCES nlp_report_sources(account_ref,message_id) ON DELETE CASCADE,
 CHECK((task='message_topics' AND span_start=-1 AND span_end=-1 AND literal_key IS NULL AND reason IS NULL)
    OR (task='concept_mentions' AND span_start>=0 AND span_end>span_start AND (literal_key IS NULL)=(reason IS NOT NULL))),
 CHECK(phrase_id IS NULL OR literal_key IS NOT NULL)
) WITHOUT ROWID;
CREATE INDEX nlp_report_category ON nlp_report_findings(account_ref,task,category_id);
CREATE INDEX nlp_report_node ON nlp_report_findings(account_ref,node_id) WHERE node_id IS NOT NULL;
CREATE INDEX nlp_report_phrase ON nlp_report_findings(account_ref,phrase_id) WHERE phrase_id IS NOT NULL;

-- Index the unqueued population separately from retained job results.
ALTER TABLE nlp_sources ADD COLUMN has_job INTEGER NOT NULL DEFAULT 0 CHECK(has_job IN (0,1));
UPDATE nlp_sources SET has_job=1 WHERE EXISTS (
 SELECT 1 FROM nlp_jobs j WHERE j.account_ref=nlp_sources.account_ref AND j.source_ref=nlp_sources.source_ref
);
CREATE INDEX nlp_sources_unqueued ON nlp_sources(account_ref,seen_epoch,lane DESC,source_ref) WHERE has_job=0;
CREATE INDEX nlp_jobs_active_lane ON nlp_jobs(account_ref,lane,source_ref) WHERE state IN ('pending','running');
CREATE INDEX nlp_jobs_pending_source ON nlp_jobs(account_ref,source_ref) WHERE state='pending';

CREATE TRIGGER nlp_sources_attach_existing_job AFTER INSERT ON nlp_sources
WHEN EXISTS(SELECT 1 FROM nlp_jobs WHERE account_ref=NEW.account_ref AND source_ref=NEW.source_ref)
BEGIN
 UPDATE nlp_sources SET has_job=1 WHERE account_ref=NEW.account_ref AND source_ref=NEW.source_ref AND has_job=0;
END;

CREATE TRIGGER nlp_jobs_attach_source AFTER INSERT ON nlp_jobs
BEGIN
 UPDATE nlp_sources SET has_job=1 WHERE account_ref=NEW.account_ref AND source_ref=NEW.source_ref AND has_job=0;
END;

CREATE TRIGGER nlp_jobs_detach_source AFTER DELETE ON nlp_jobs
BEGIN
 UPDATE nlp_sources SET has_job=0 WHERE account_ref=OLD.account_ref AND source_ref=OLD.source_ref AND has_job=1;
END;

CREATE TRIGGER nlp_jobs_move_source AFTER UPDATE OF account_ref,source_ref ON nlp_jobs
WHEN NEW.account_ref IS NOT OLD.account_ref OR NEW.source_ref IS NOT OLD.source_ref
BEGIN
 UPDATE nlp_sources SET has_job=0 WHERE account_ref=OLD.account_ref AND source_ref=OLD.source_ref AND has_job=1;
 UPDATE nlp_sources SET has_job=1 WHERE account_ref=NEW.account_ref AND source_ref=NEW.source_ref AND has_job=0;
END;

ALTER TABLE nlp_jobs ADD COLUMN integrity_reason TEXT
    CHECK(integrity_reason IS NULL OR state='abandoned');

CREATE TRIGGER nlp_jobs_no_displacing_insert
BEFORE INSERT ON nlp_jobs
WHEN NEW.state='running' AND EXISTS (
 SELECT 1 FROM nlp_jobs INDEXED BY nlp_one_running_job
 WHERE state='running' AND (account_ref,source_ref) IS NOT (NEW.account_ref,NEW.source_ref)
)
BEGIN
 SELECT RAISE(ABORT,'nlp_job_conflict');
END;

CREATE TRIGGER nlp_jobs_no_displacing_update
BEFORE UPDATE OF account_ref,source_ref,state ON nlp_jobs
WHEN ((NEW.account_ref,NEW.source_ref) IS NOT (OLD.account_ref,OLD.source_ref) AND EXISTS (
 SELECT 1 FROM nlp_jobs WHERE account_ref=NEW.account_ref AND source_ref=NEW.source_ref
)) OR (NEW.state='running' AND EXISTS (
 SELECT 1 FROM nlp_jobs INDEXED BY nlp_one_running_job
 WHERE state='running' AND (account_ref,source_ref) IS NOT (OLD.account_ref,OLD.source_ref)
))
BEGIN
 SELECT RAISE(ABORT,'nlp_job_conflict');
END;

CREATE TABLE nlp_queue_positions (
 account_ref TEXT PRIMARY KEY REFERENCES nlp_accounts(account_ref) ON DELETE CASCADE,
 canonical_pair TEXT NOT NULL,
 selection TEXT NOT NULL,
 store_id TEXT NOT NULL,
 applied_revision INTEGER NOT NULL CHECK(applied_revision>=0),
 source_revision INTEGER NOT NULL CHECK(source_revision>=0),
 source_token TEXT NOT NULL,
 initialized INTEGER NOT NULL CHECK(initialized IN (0,1)),
 covered_revision INTEGER NOT NULL CHECK(covered_revision>=0),
 sweep TEXT NOT NULL,
 receipts TEXT NOT NULL
) WITHOUT ROWID;

ALTER TABLE nlp_jobs ADD COLUMN mention_outcome TEXT
 CHECK(mention_outcome IN ('assessed','partly_read','pending','unreadable'));
ALTER TABLE nlp_sources ADD COLUMN queue_valid_until REAL;
CREATE INDEX nlp_queue_message ON nlp_sources(account_ref,message_id,source_ref);
CREATE INDEX nlp_queue_conversation ON nlp_sources(account_ref,conversation_id,message_id,source_ref);
CREATE INDEX nlp_queue_expiry ON nlp_sources(account_ref,queue_valid_until,source_ref)
 WHERE queue_valid_until IS NOT NULL;

-- Extend the closed name set without resetting existing totals or failed audits.
CREATE TEMP TABLE saved_capacity AS SELECT * FROM analytics_capacity;
DROP TABLE analytics_capacity;
CREATE TABLE analytics_capacity (
 name TEXT PRIMARY KEY CHECK(name IN ('account_rows','source_rows','record_bytes','snapshot_bytes','report_rows','literal_bytes')),
 value INTEGER NOT NULL CHECK(typeof(value)='integer' AND value>=0),
 audit_failed INTEGER NOT NULL DEFAULT 0 CHECK(audit_failed IN (0,1))
) WITHOUT ROWID;

INSERT INTO analytics_capacity SELECT * FROM saved_capacity;
DROP TABLE saved_capacity;
INSERT INTO analytics_capacity(name,value) VALUES ('report_rows',0),('literal_bytes',0);

CREATE TRIGGER analytics_capacity_no_delete BEFORE DELETE ON analytics_capacity
BEGIN
 SELECT RAISE(ABORT,'capacity_value_invalid');
END;

CREATE TRIGGER analytics_capacity_no_replace BEFORE INSERT ON analytics_capacity
WHEN EXISTS(SELECT 1 FROM analytics_capacity WHERE name=NEW.name)
BEGIN
 SELECT RAISE(ABORT,'capacity_value_invalid');
END;

CREATE TRIGGER analytics_capacity_no_rename BEFORE UPDATE OF name ON analytics_capacity
BEGIN
 SELECT RAISE(ABORT,'capacity_value_invalid');
END;

-- Charge original record bytes even though only the digest survives here.
-- Report payload uses UTF-8 bytes and eight bytes per numeric field.
-- Literal keys, node IDs and phrase IDs are the optional part, charged separately.

CREATE TRIGGER analytics_capacity_nlp_report_sources_immutable BEFORE UPDATE ON nlp_report_sources
BEGIN SELECT RAISE(ABORT,'capacity_contributor_immutable'); END;
CREATE TRIGGER analytics_capacity_nlp_report_sources_no_displacing_insert BEFORE INSERT ON nlp_report_sources
WHEN EXISTS(SELECT 1 FROM nlp_report_sources WHERE account_ref=NEW.account_ref AND message_id=NEW.message_id)
BEGIN SELECT RAISE(ABORT,'capacity_contributor_conflict'); END;
CREATE TRIGGER analytics_capacity_nlp_report_sources_insert AFTER INSERT ON nlp_report_sources
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('report_rows',(1)),
  ('record_bytes',(NEW.record_bytes)),
  ('snapshot_bytes',(48+length(CAST(NEW.account_ref||NEW.message_id||NEW.conversation_id||
      NEW.source_ref||NEW.source_version||NEW.speaker_ref||
      NEW.status||coalesce(NEW.coverage,'')||coalesce(NEW.contribution_id,'')||
      coalesce(NEW.record_sha256,'')||NEW.direction||NEW.conversation_ref||
      coalesce(NEW.topic_coverage,'')||coalesce(NEW.invalid_reason,'') AS BLOB))));
END;
CREATE TRIGGER analytics_capacity_nlp_report_sources_delete AFTER DELETE ON nlp_report_sources
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('report_rows',-(1)),
  ('record_bytes',-(OLD.record_bytes)),
  ('snapshot_bytes',-(48+length(CAST(OLD.account_ref||OLD.message_id||OLD.conversation_id||
      OLD.source_ref||OLD.source_version||OLD.speaker_ref||
      OLD.status||coalesce(OLD.coverage,'')||coalesce(OLD.contribution_id,'')||
      coalesce(OLD.record_sha256,'')||OLD.direction||OLD.conversation_ref||
      coalesce(OLD.topic_coverage,'')||coalesce(OLD.invalid_reason,'') AS BLOB))));
END;

CREATE TRIGGER analytics_capacity_nlp_report_findings_immutable BEFORE UPDATE ON nlp_report_findings
BEGIN SELECT RAISE(ABORT,'capacity_contributor_immutable'); END;
CREATE TRIGGER analytics_capacity_nlp_report_findings_no_displacing_insert BEFORE INSERT ON nlp_report_findings
WHEN EXISTS(SELECT 1 FROM nlp_report_findings WHERE account_ref=NEW.account_ref AND message_id=NEW.message_id AND span_start=NEW.span_start AND span_end=NEW.span_end AND category_id=NEW.category_id)
BEGIN SELECT RAISE(ABORT,'capacity_contributor_conflict'); END;
CREATE TRIGGER analytics_capacity_nlp_report_findings_insert AFTER INSERT ON nlp_report_findings
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('snapshot_bytes',(16+length(CAST(NEW.account_ref||NEW.message_id||NEW.category_id||
      NEW.task||coalesce(NEW.reason,'') AS BLOB)))),
  ('literal_bytes',(length(CAST(coalesce(NEW.literal_key,'')||coalesce(NEW.phrase_id,'')||coalesce(NEW.node_id,'') AS BLOB))));
END;
CREATE TRIGGER analytics_capacity_nlp_report_findings_delete AFTER DELETE ON nlp_report_findings
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('snapshot_bytes',-(16+length(CAST(OLD.account_ref||OLD.message_id||OLD.category_id||
      OLD.task||coalesce(OLD.reason,'') AS BLOB)))),
  ('literal_bytes',-(length(CAST(coalesce(OLD.literal_key,'')||coalesce(OLD.phrase_id,'')||coalesce(OLD.node_id,'') AS BLOB))));
END;

-- Retire only generations bound to the disposable snapshot. Startup cancels
-- reservations whose generation is gone. Shared graph segments keep their owners.
UPDATE projection_generations SET status='retired',retired_at=strftime('%Y-%m-%dT%H:%M:%f000Z','now')
 WHERE pipeline_revision LIKE '%+nlp.snapshot.v1%' AND status!='retired';
DELETE FROM graph_owned_edges WHERE generation_id IN
 (SELECT generation_id FROM projection_generations WHERE pipeline_revision LIKE '%+nlp.snapshot.v1%');
DELETE FROM graph_owned_nodes WHERE generation_id IN
 (SELECT generation_id FROM projection_generations WHERE pipeline_revision LIKE '%+nlp.snapshot.v1%');
DELETE FROM projection_generations WHERE pipeline_revision LIKE '%+nlp.snapshot.v1%';

-- Saved choices were checked against the former catalog before this transaction.
-- Keep the account's phrase namespace. Rebuild only from sealed canonical results.
DROP TABLE nlp_generation_refs;
DROP TABLE nlp_literal_publication_batches;
DROP TABLE nlp_literal_publications;
DROP TABLE nlp_literal_derivation_batches;
DROP TABLE nlp_literal_derivations;
DROP TABLE nlp_snapshot_members;
DROP TABLE nlp_snapshot_expirations;
DROP TABLE nlp_snapshot_inventory;
DROP TABLE nlp_snapshot_source_pages;
DROP TABLE nlp_snapshots;
DROP TABLE nlp_record_bindings;
DROP TABLE nlp_record_origins;
DROP TABLE nlp_records;
DROP TABLE nlp_reclamation_cursor;
DROP TABLE nlp_origin_epochs;
UPDATE analytics_capacity SET value=0 WHERE name IN ('record_bytes','snapshot_bytes');

-- Resume interrupted deletions from the beginning under the new ownership rules.
UPDATE nlp_erasure_state SET phase=CASE WHEN account_wide>0 THEN 'erase' ELSE 'scan' END,
 identity='',cursor='[]',due_at=NULL WHERE phase!='complete';
ALTER TABLE nlp_erasure_state DROP COLUMN record_cursor;
ALTER TABLE nlp_erasure_state DROP COLUMN indexed_schema;

-- One epoch fences queue reconciliation against concurrent changes.
ALTER TABLE nlp_accounts DROP COLUMN inventory_digest;
ALTER TABLE nlp_accounts DROP COLUMN scan_cursor;
ALTER TABLE nlp_accounts DROP COLUMN scan_identity;
ALTER TABLE nlp_accounts DROP COLUMN acknowledged_revision;
ALTER TABLE nlp_accounts DROP COLUMN availability_revision;
ALTER TABLE nlp_accounts DROP COLUMN completion_revision;
ALTER TABLE nlp_accounts RENAME COLUMN notification_revision TO queue_epoch;
