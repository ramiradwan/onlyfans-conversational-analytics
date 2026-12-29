-- A report from sources with no deadline has no scheduled expiry.
-- Replace the column in place so the findings that reference each row stay intact.
DROP INDEX nlp_report_sources_expiry;
DROP TRIGGER analytics_capacity_nlp_report_sources_immutable;
ALTER TABLE nlp_report_sources RENAME COLUMN valid_until TO previous_deadline;
ALTER TABLE nlp_report_sources ADD COLUMN valid_until REAL;
UPDATE nlp_report_sources SET valid_until=previous_deadline;
ALTER TABLE nlp_report_sources DROP COLUMN previous_deadline;
CREATE TRIGGER analytics_capacity_nlp_report_sources_immutable BEFORE UPDATE ON nlp_report_sources
BEGIN SELECT RAISE(ABORT,'capacity_contributor_immutable'); END;
CREATE INDEX nlp_report_sources_expiry ON nlp_report_sources(account_ref,valid_until);

-- Older publications have no policy in their source cut. Ask the scheduler
-- for a fresh capture even if there is no new message.
UPDATE nlp_report_state SET queue_completion_revision=0 WHERE queue_completion_revision IS NULL;

-- Charge each location by its UTF-8 keys so an ordinary history has no fixed message count.
CREATE TEMP TABLE saved_capacity AS SELECT * FROM analytics_capacity;
DROP TABLE analytics_capacity;
CREATE TABLE analytics_capacity (
 name TEXT PRIMARY KEY CHECK(name IN ('account_rows','source_rows','record_bytes','report_rows','literal_bytes','queue_locator_bytes','report_locator_bytes')),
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

INSERT INTO analytics_capacity(name,value)
 SELECT 'queue_locator_bytes',coalesce(sum(length(CAST(account_ref AS BLOB))+length(CAST(source_ref AS BLOB))+length(CAST(conversation_id AS BLOB))+length(CAST(message_id AS BLOB))),0) FROM nlp_sources;
CREATE TRIGGER analytics_capacity_queue_locator_insert AFTER INSERT ON nlp_sources
BEGIN
 INSERT INTO analytics_capacity_delta VALUES('queue_locator_bytes',length(CAST(NEW.account_ref AS BLOB))+length(CAST(NEW.source_ref AS BLOB))+length(CAST(NEW.conversation_id AS BLOB))+length(CAST(NEW.message_id AS BLOB)));
END;
CREATE TRIGGER analytics_capacity_queue_locator_delete AFTER DELETE ON nlp_sources
BEGIN
 INSERT INTO analytics_capacity_delta VALUES('queue_locator_bytes',-(length(CAST(OLD.account_ref AS BLOB))+length(CAST(OLD.source_ref AS BLOB))+length(CAST(OLD.conversation_id AS BLOB))+length(CAST(OLD.message_id AS BLOB))));
END;

INSERT INTO analytics_capacity(name,value)
 SELECT 'report_locator_bytes',coalesce(sum(length(CAST(account_ref AS BLOB))+length(CAST(source_ref AS BLOB))+length(CAST(conversation_id AS BLOB))+length(CAST(message_id AS BLOB))),0) FROM nlp_report_sources;
CREATE TRIGGER analytics_capacity_report_locator_insert AFTER INSERT ON nlp_report_sources
BEGIN
 INSERT INTO analytics_capacity_delta VALUES('report_locator_bytes',length(CAST(NEW.account_ref AS BLOB))+length(CAST(NEW.source_ref AS BLOB))+length(CAST(NEW.conversation_id AS BLOB))+length(CAST(NEW.message_id AS BLOB)));
END;
CREATE TRIGGER analytics_capacity_report_locator_delete AFTER DELETE ON nlp_report_sources
BEGIN
 INSERT INTO analytics_capacity_delta VALUES('report_locator_bytes',-(length(CAST(OLD.account_ref AS BLOB))+length(CAST(OLD.source_ref AS BLOB))+length(CAST(OLD.conversation_id AS BLOB))+length(CAST(OLD.message_id AS BLOB))));
END;

CREATE TRIGGER analytics_capacity_queue_locator_update AFTER UPDATE OF conversation_id,message_id ON nlp_sources
BEGIN
 INSERT INTO analytics_capacity_delta VALUES('queue_locator_bytes',
  (length(CAST(NEW.account_ref AS BLOB))+length(CAST(NEW.source_ref AS BLOB))+length(CAST(NEW.conversation_id AS BLOB))+length(CAST(NEW.message_id AS BLOB)))-(length(CAST(OLD.account_ref AS BLOB))+length(CAST(OLD.source_ref AS BLOB))+length(CAST(OLD.conversation_id AS BLOB))+length(CAST(OLD.message_id AS BLOB))));
END;
