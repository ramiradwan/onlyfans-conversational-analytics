-- Keep the publication fence so the report contract invalidates the retired rows.
DELETE FROM nlp_report_sources;
DROP TABLE nlp_report_findings;
DROP TABLE nlp_literal_accounts;

DROP TRIGGER analytics_capacity_nlp_report_sources_insert;
DROP TRIGGER analytics_capacity_nlp_report_sources_delete;
CREATE TEMP TABLE saved_capacity AS SELECT * FROM analytics_capacity WHERE name!='snapshot_bytes';
DROP TABLE analytics_capacity;
CREATE TABLE analytics_capacity (
 name TEXT PRIMARY KEY CHECK(name IN ('account_rows','source_rows','record_bytes','report_rows','literal_bytes')),
 value INTEGER NOT NULL CHECK(typeof(value)='integer' AND value>=0),
 audit_failed INTEGER NOT NULL DEFAULT 0 CHECK(audit_failed IN (0,1))
) WITHOUT ROWID;
INSERT INTO analytics_capacity SELECT * FROM saved_capacity;
DROP TABLE saved_capacity;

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

CREATE TRIGGER analytics_capacity_nlp_report_sources_insert AFTER INSERT ON nlp_report_sources
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('report_rows',(1)),
  ('record_bytes',(NEW.record_bytes));
END;
CREATE TRIGGER analytics_capacity_nlp_report_sources_delete AFTER DELETE ON nlp_report_sources
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('report_rows',-(1)),
  ('record_bytes',-(OLD.record_bytes));
END;

ALTER TABLE nlp_report_state RENAME TO prior_report_state;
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
 queue_completion_revision INTEGER CHECK(queue_completion_revision>=0)
) WITHOUT ROWID;
INSERT INTO nlp_report_state(account_ref,publication_id,publication_revision,canonical_store_id,pair_incarnation,selection_version,selection_state,enrollment_id,profile_sha256,cut_at,applied_change_revision,applied_safety_revision,applied_contribution_revision,contract,availability,unavailable_reason,complete,earliest_expiry,invalid_count,selection_installation_id,source_revision,scan_complete,queue_completion_revision)
 SELECT account_ref,publication_id,publication_revision,canonical_store_id,pair_incarnation,selection_version,selection_state,enrollment_id,profile_sha256,cut_at,applied_change_revision,applied_safety_revision,applied_contribution_revision,contract,availability,unavailable_reason,complete,earliest_expiry,invalid_count,selection_installation_id,source_revision,scan_complete,queue_completion_revision FROM prior_report_state;
DROP TABLE prior_report_state;


CREATE TABLE nlp_subjects (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 account_ref TEXT NOT NULL,
 key TEXT NOT NULL CHECK(length(CAST(key AS BLOB))>0),
 mentions INTEGER NOT NULL DEFAULT 0 CHECK(mentions>=0),
 senders INTEGER NOT NULL DEFAULT 0 CHECK(senders>=0),
 messages INTEGER NOT NULL DEFAULT 0 CHECK(messages>=0),
 occurrences INTEGER NOT NULL DEFAULT 0 CHECK(occurrences>=0),
 UNIQUE(account_ref,key),
 CHECK(senders<=messages AND messages<=occurrences AND occurrences<=mentions)
);
CREATE INDEX nlp_subject_ranking ON nlp_subjects(account_ref,senders DESC,messages DESC,key) WHERE senders>=2;

CREATE TABLE nlp_subject_senders (
 subject_id INTEGER NOT NULL REFERENCES nlp_subjects(id) ON DELETE CASCADE,
 speaker_ref TEXT NOT NULL,
 account_ref TEXT NOT NULL,
 messages INTEGER NOT NULL CHECK(messages>=0),
 occurrences INTEGER NOT NULL CHECK(occurrences>=messages),
 last_seen REAL NOT NULL,
 PRIMARY KEY(subject_id,speaker_ref)
) WITHOUT ROWID;
CREATE TRIGGER nlp_subject_sender_identity_immutable
BEFORE UPDATE OF subject_id,speaker_ref,account_ref ON nlp_subject_senders
BEGIN SELECT RAISE(ABORT,'capacity_contributor_immutable'); END;
CREATE TRIGGER nlp_subject_sender_no_displacing_insert BEFORE INSERT ON nlp_subject_senders
WHEN EXISTS(SELECT 1 FROM nlp_subject_senders WHERE subject_id=NEW.subject_id AND speaker_ref=NEW.speaker_ref)
BEGIN SELECT RAISE(ABORT,'capacity_contributor_conflict'); END;
CREATE INDEX nlp_subjects_by_sender ON nlp_subject_senders(account_ref,speaker_ref,last_seen DESC);
CREATE TABLE nlp_subject_totals (
 account_ref TEXT PRIMARY KEY,
 recurring INTEGER NOT NULL CHECK(recurring>=0),
 occurrences INTEGER NOT NULL CHECK(occurrences>=0)
) WITHOUT ROWID;

CREATE TABLE nlp_report_fan_coverage (
 account_ref TEXT NOT NULL,
 coverage TEXT NOT NULL,
 messages INTEGER NOT NULL CHECK(messages>=0),
 unrepresentable INTEGER NOT NULL CHECK(unrepresentable>=0),
 PRIMARY KEY(account_ref,coverage)
) WITHOUT ROWID;
CREATE INDEX nlp_report_source_ref ON nlp_report_sources(account_ref,source_ref);
CREATE INDEX nlp_report_fan_time ON nlp_report_sources(account_ref,sent_at) WHERE participant=1;
CREATE TRIGGER nlp_report_fan_coverage_insert AFTER INSERT ON nlp_report_sources
WHEN NEW.participant=1 AND NEW.coverage IS NOT NULL
BEGIN
 INSERT INTO nlp_report_fan_coverage VALUES(NEW.account_ref,NEW.coverage,1,NEW.unrepresentable)
 ON CONFLICT(account_ref,coverage) DO UPDATE SET messages=messages+1,
  unrepresentable=unrepresentable+NEW.unrepresentable;
END;
CREATE TRIGGER nlp_report_fan_coverage_delete AFTER DELETE ON nlp_report_sources
WHEN OLD.participant=1 AND OLD.coverage IS NOT NULL
BEGIN
 UPDATE nlp_report_fan_coverage SET messages=messages-1,unrepresentable=unrepresentable-OLD.unrepresentable
  WHERE account_ref=OLD.account_ref AND coverage=OLD.coverage;
 DELETE FROM nlp_report_fan_coverage WHERE account_ref=OLD.account_ref AND coverage=OLD.coverage AND messages=0;
END;

CREATE TABLE nlp_report_task_coverage (
 account_ref TEXT NOT NULL,
 task TEXT NOT NULL,
 coverage TEXT NOT NULL,
 messages INTEGER NOT NULL CHECK(messages>=0),
 PRIMARY KEY(account_ref,task,coverage)
) WITHOUT ROWID;
CREATE TRIGGER nlp_report_task_coverage_insert AFTER INSERT ON nlp_report_sources
BEGIN
 INSERT INTO nlp_report_task_coverage VALUES
  (NEW.account_ref,'concept_mentions',coalesce(NEW.coverage,''),1),
  (NEW.account_ref,'message_topics',coalesce(NEW.topic_coverage,''),1)
 ON CONFLICT(account_ref,task,coverage) DO UPDATE SET messages=messages+1;
END;
CREATE TRIGGER nlp_report_task_coverage_delete AFTER DELETE ON nlp_report_sources
BEGIN
 UPDATE nlp_report_task_coverage SET messages=messages-1
 WHERE account_ref=OLD.account_ref AND (task,coverage) IN (
  ('concept_mentions',coalesce(OLD.coverage,'')),('message_topics',coalesce(OLD.topic_coverage,'')));
 DELETE FROM nlp_report_task_coverage WHERE account_ref=OLD.account_ref AND messages=0;
END;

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
 subject_id INTEGER REFERENCES nlp_subjects(id),
 sent_at REAL NOT NULL,
 speaker_ref TEXT NOT NULL,
 participant INTEGER NOT NULL CHECK(participant IN (0,1)),
 CHECK((subject_id IS NULL)=(literal_key IS NULL)),
 PRIMARY KEY(account_ref,message_id,span_start,span_end,category_id),
 FOREIGN KEY(account_ref,message_id) REFERENCES nlp_report_sources(account_ref,message_id) ON DELETE CASCADE,
 CHECK((task='message_topics' AND span_start=-1 AND span_end=-1 AND literal_key IS NULL AND reason IS NULL)
    OR (task='concept_mentions' AND span_start>=0 AND span_end>span_start AND (literal_key IS NULL)=(reason IS NOT NULL)))
) WITHOUT ROWID;

CREATE INDEX nlp_report_category ON nlp_report_findings(account_ref,task,category_id);
CREATE INDEX nlp_report_subject_category ON nlp_report_findings(subject_id,category_id,account_ref)
 WHERE subject_id IS NOT NULL;
CREATE INDEX nlp_report_subject_evidence ON nlp_report_findings(account_ref,subject_id,sent_at DESC,message_id,span_start,span_end)
 WHERE participant=1 AND subject_id IS NOT NULL;
CREATE INDEX nlp_report_subject_fan ON nlp_report_findings(account_ref,speaker_ref,subject_id,sent_at DESC)
 WHERE participant=1 AND subject_id IS NOT NULL;
CREATE INDEX nlp_report_literal_refusal ON nlp_report_findings(account_ref,reason)
 WHERE reason IN ('capacity','policy_unavailable');

CREATE TRIGGER nlp_report_finding_check_source BEFORE INSERT ON nlp_report_findings
WHEN NOT EXISTS(SELECT 1 FROM nlp_report_sources WHERE account_ref=NEW.account_ref AND message_id=NEW.message_id
 AND sent_at=NEW.sent_at AND speaker_ref=NEW.speaker_ref AND participant=NEW.participant)
BEGIN SELECT RAISE(ABORT,'report_finding_source_mismatch'); END;
CREATE TRIGGER nlp_report_finding_check_subject BEFORE INSERT ON nlp_report_findings
WHEN NEW.subject_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM nlp_subjects WHERE id=NEW.subject_id AND account_ref=NEW.account_ref)
BEGIN SELECT RAISE(ABORT,'report_finding_subject_mismatch'); END;
CREATE TRIGGER nlp_subject_identity_immutable BEFORE UPDATE OF id,account_ref,key ON nlp_subjects
BEGIN SELECT RAISE(ABORT,'capacity_contributor_immutable'); END;
CREATE TRIGGER nlp_subject_no_displacing_insert BEFORE INSERT ON nlp_subjects
WHEN EXISTS(SELECT 1 FROM nlp_subjects WHERE account_ref=NEW.account_ref AND key=NEW.key)
 OR EXISTS(SELECT 1 FROM nlp_subjects WHERE id=NEW.id)
BEGIN SELECT RAISE(ABORT,'capacity_contributor_conflict'); END;

CREATE TRIGGER nlp_subject_total_update AFTER UPDATE OF senders,occurrences ON nlp_subjects
WHEN NEW.senders>=2 OR OLD.senders>=2
BEGIN
 INSERT INTO nlp_subject_totals VALUES(NEW.account_ref,0,0) ON CONFLICT(account_ref) DO NOTHING;
 UPDATE nlp_subject_totals SET recurring=recurring+(NEW.senders>=2)-(OLD.senders>=2),
  occurrences=occurrences+CASE WHEN NEW.senders>=2 THEN NEW.occurrences ELSE 0 END
                         -CASE WHEN OLD.senders>=2 THEN OLD.occurrences ELSE 0 END
  WHERE account_ref=NEW.account_ref;
 DELETE FROM nlp_subject_totals WHERE account_ref=NEW.account_ref AND recurring=0;
END;

CREATE TRIGGER nlp_subject_count_insert AFTER INSERT ON nlp_report_findings
WHEN NEW.subject_id IS NOT NULL
BEGIN
 UPDATE nlp_subjects SET mentions=mentions+1 WHERE id=NEW.subject_id;
 UPDATE nlp_subjects SET
  senders=senders+NOT EXISTS(SELECT 1 FROM nlp_subject_senders WHERE subject_id=NEW.subject_id AND speaker_ref=NEW.speaker_ref),
  messages=messages+NOT EXISTS(SELECT 1 FROM nlp_report_findings INDEXED BY nlp_report_subject_evidence
   WHERE account_ref=NEW.account_ref AND subject_id=NEW.subject_id AND participant=1 AND subject_id IS NOT NULL
    AND sent_at=NEW.sent_at AND message_id=NEW.message_id AND (span_start,span_end,category_id)!=(NEW.span_start,NEW.span_end,NEW.category_id)),
  occurrences=occurrences+NOT EXISTS(SELECT 1 FROM nlp_report_findings INDEXED BY nlp_report_subject_evidence
   WHERE account_ref=NEW.account_ref AND subject_id=NEW.subject_id AND participant=1 AND subject_id IS NOT NULL
    AND sent_at=NEW.sent_at AND message_id=NEW.message_id AND span_start=NEW.span_start AND span_end=NEW.span_end AND category_id!=NEW.category_id)
 WHERE id=NEW.subject_id AND NEW.participant=1;

 UPDATE nlp_subject_senders SET messages=messages+NOT EXISTS(
   SELECT 1 FROM nlp_report_findings INDEXED BY nlp_report_subject_evidence
   WHERE account_ref=NEW.account_ref AND subject_id=NEW.subject_id AND participant=1 AND subject_id IS NOT NULL
    AND sent_at=NEW.sent_at AND message_id=NEW.message_id
    AND (span_start,span_end)!=(NEW.span_start,NEW.span_end)),
  occurrences=occurrences+1,last_seen=max(last_seen,NEW.sent_at)
 WHERE subject_id=NEW.subject_id AND speaker_ref=NEW.speaker_ref AND NEW.participant=1 AND NOT EXISTS(
   SELECT 1 FROM nlp_report_findings INDEXED BY nlp_report_subject_evidence
   WHERE account_ref=NEW.account_ref AND subject_id=NEW.subject_id AND participant=1 AND subject_id IS NOT NULL
    AND sent_at=NEW.sent_at AND message_id=NEW.message_id AND span_start=NEW.span_start AND span_end=NEW.span_end
    AND category_id!=NEW.category_id);
 INSERT INTO nlp_subject_senders
 SELECT NEW.subject_id,NEW.speaker_ref,NEW.account_ref,1,1,NEW.sent_at
 WHERE NEW.participant=1 AND NOT EXISTS(
   SELECT 1 FROM nlp_subject_senders WHERE subject_id=NEW.subject_id AND speaker_ref=NEW.speaker_ref);
END;
CREATE TRIGGER nlp_subject_count_delete AFTER DELETE ON nlp_report_findings
WHEN OLD.subject_id IS NOT NULL
BEGIN
 UPDATE nlp_subject_senders SET
  messages=messages-NOT EXISTS(SELECT 1 FROM nlp_report_findings INDEXED BY nlp_report_subject_evidence
   WHERE account_ref=OLD.account_ref AND subject_id=OLD.subject_id AND participant=1 AND subject_id IS NOT NULL
    AND sent_at=OLD.sent_at AND message_id=OLD.message_id),
  occurrences=occurrences-1,
  last_seen=coalesce((SELECT sent_at FROM nlp_report_findings INDEXED BY nlp_report_subject_fan
   WHERE account_ref=OLD.account_ref AND speaker_ref=OLD.speaker_ref AND subject_id=OLD.subject_id
    AND participant=1 AND subject_id IS NOT NULL ORDER BY sent_at DESC LIMIT 1),OLD.sent_at)
 WHERE subject_id=OLD.subject_id AND speaker_ref=OLD.speaker_ref AND OLD.participant=1
  AND NOT EXISTS(SELECT 1 FROM nlp_report_findings INDEXED BY nlp_report_subject_evidence
   WHERE account_ref=OLD.account_ref AND subject_id=OLD.subject_id AND participant=1 AND subject_id IS NOT NULL
    AND sent_at=OLD.sent_at AND message_id=OLD.message_id AND span_start=OLD.span_start AND span_end=OLD.span_end);
 DELETE FROM nlp_subject_senders WHERE subject_id=OLD.subject_id AND speaker_ref=OLD.speaker_ref AND occurrences=0;
 UPDATE nlp_subjects SET mentions=mentions-1,
  senders=senders-(OLD.participant=1 AND NOT EXISTS(
   SELECT 1 FROM nlp_subject_senders WHERE subject_id=OLD.subject_id AND speaker_ref=OLD.speaker_ref)),
  messages=messages-(OLD.participant=1 AND NOT EXISTS(
   SELECT 1 FROM nlp_report_findings INDEXED BY nlp_report_subject_evidence
    WHERE account_ref=OLD.account_ref AND subject_id=OLD.subject_id AND participant=1 AND subject_id IS NOT NULL
     AND sent_at=OLD.sent_at AND message_id=OLD.message_id)),
  occurrences=occurrences-(OLD.participant=1 AND NOT EXISTS(
   SELECT 1 FROM nlp_report_findings INDEXED BY nlp_report_subject_evidence
    WHERE account_ref=OLD.account_ref AND subject_id=OLD.subject_id AND participant=1 AND subject_id IS NOT NULL
     AND sent_at=OLD.sent_at AND message_id=OLD.message_id AND span_start=OLD.span_start AND span_end=OLD.span_end))
 WHERE id=OLD.subject_id;
 DELETE FROM nlp_subjects WHERE id=OLD.subject_id AND mentions=0;
END;

CREATE TRIGGER analytics_capacity_subject_insert AFTER INSERT ON nlp_subjects
BEGIN
 INSERT INTO analytics_capacity_delta VALUES('literal_bytes',length(CAST(NEW.key AS BLOB)));
END;
CREATE TRIGGER analytics_capacity_subject_delete AFTER DELETE ON nlp_subjects
BEGIN
 INSERT INTO analytics_capacity_delta VALUES('literal_bytes',-length(CAST(OLD.key AS BLOB)));
END;

CREATE TRIGGER analytics_capacity_nlp_report_findings_immutable BEFORE UPDATE ON nlp_report_findings
BEGIN SELECT RAISE(ABORT,'capacity_contributor_immutable'); END;
CREATE TRIGGER analytics_capacity_nlp_report_findings_no_displacing_insert BEFORE INSERT ON nlp_report_findings
WHEN EXISTS(SELECT 1 FROM nlp_report_findings WHERE account_ref=NEW.account_ref AND message_id=NEW.message_id AND span_start=NEW.span_start AND span_end=NEW.span_end AND category_id=NEW.category_id)
BEGIN SELECT RAISE(ABORT,'capacity_contributor_conflict'); END;
CREATE TRIGGER analytics_capacity_nlp_report_findings_insert AFTER INSERT ON nlp_report_findings
BEGIN
 INSERT INTO analytics_capacity_delta VALUES('literal_bytes',length(CAST(coalesce(NEW.literal_key,'') AS BLOB)));
END;
CREATE TRIGGER analytics_capacity_nlp_report_findings_delete AFTER DELETE ON nlp_report_findings
BEGIN
 INSERT INTO analytics_capacity_delta VALUES('literal_bytes',-length(CAST(coalesce(OLD.literal_key,'') AS BLOB)));
END;
