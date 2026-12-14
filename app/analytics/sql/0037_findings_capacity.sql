-- Capacity values follow contributor writes in the same store transaction.
CREATE TABLE analytics_capacity (
 name TEXT PRIMARY KEY CHECK(name IN ('account_rows','source_rows','record_bytes','snapshot_bytes')),
 value INTEGER NOT NULL CHECK(typeof(value)='integer' AND value>=0),
 audit_failed INTEGER NOT NULL DEFAULT 0 CHECK(audit_failed IN (0,1))
) WITHOUT ROWID;

INSERT INTO analytics_capacity(name,value) VALUES
 ('account_rows',(SELECT count(*) FROM nlp_accounts)),
 ('source_rows',(SELECT count(*) FROM nlp_sources)),
 ('record_bytes',(SELECT COALESCE(sum(length(document)),0) FROM nlp_records)),
 ('snapshot_bytes',(SELECT COALESCE(sum(length(document)),0) FROM nlp_snapshots)
                  +(SELECT COALESCE(sum(length(document)),0) FROM nlp_snapshot_source_pages));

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

CREATE VIEW analytics_capacity_delta AS SELECT NULL AS name,NULL AS amount WHERE 0;
CREATE TRIGGER analytics_capacity_apply INSTEAD OF INSERT ON analytics_capacity_delta
BEGIN
 UPDATE analytics_capacity SET value=value+NEW.amount
  WHERE name=NEW.name AND typeof(value)='integer' AND value>=0 AND typeof(NEW.amount)='integer'
    AND typeof(value+NEW.amount)='integer' AND value+NEW.amount>=0;
 SELECT CASE WHEN changes()<>1 THEN RAISE(ABORT,'capacity_value_invalid') END;
END;

CREATE TRIGGER analytics_capacity_nlp_accounts_insert AFTER INSERT ON nlp_accounts
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('account_rows',1);
END;

CREATE TRIGGER analytics_capacity_nlp_accounts_delete AFTER DELETE ON nlp_accounts
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('account_rows',-1);
END;

CREATE TRIGGER analytics_capacity_nlp_sources_insert AFTER INSERT ON nlp_sources
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('source_rows',1);
END;

CREATE TRIGGER analytics_capacity_nlp_sources_delete AFTER DELETE ON nlp_sources
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('source_rows',-1);
END;

CREATE TRIGGER analytics_capacity_nlp_records_insert AFTER INSERT ON nlp_records
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('record_bytes',length(NEW.document));
END;

CREATE TRIGGER analytics_capacity_nlp_records_delete AFTER DELETE ON nlp_records
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('record_bytes',-length(OLD.document));
END;

CREATE TRIGGER analytics_capacity_nlp_snapshots_insert AFTER INSERT ON nlp_snapshots
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('snapshot_bytes',length(NEW.document));
END;

CREATE TRIGGER analytics_capacity_nlp_snapshots_delete AFTER DELETE ON nlp_snapshots
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('snapshot_bytes',-length(OLD.document));
END;

CREATE TRIGGER analytics_capacity_nlp_snapshot_source_pages_insert AFTER INSERT ON nlp_snapshot_source_pages
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('snapshot_bytes',length(NEW.document));
END;

CREATE TRIGGER analytics_capacity_nlp_snapshot_source_pages_delete AFTER DELETE ON nlp_snapshot_source_pages
BEGIN
 INSERT INTO analytics_capacity_delta VALUES
  ('snapshot_bytes',-length(OLD.document));
END;

CREATE TRIGGER analytics_capacity_nlp_accounts_no_displacing_insert
BEFORE INSERT ON nlp_accounts
WHEN EXISTS(SELECT 1 FROM nlp_accounts WHERE account_ref=NEW.account_ref)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER analytics_capacity_nlp_sources_no_displacing_insert
BEFORE INSERT ON nlp_sources
WHEN EXISTS(SELECT 1 FROM nlp_sources WHERE account_ref=NEW.account_ref AND source_ref=NEW.source_ref)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER analytics_capacity_nlp_records_no_displacing_insert
BEFORE INSERT ON nlp_records
WHEN EXISTS(SELECT 1 FROM nlp_records WHERE account_ref=NEW.account_ref AND record_digest=NEW.record_digest)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER analytics_capacity_nlp_snapshots_no_displacing_insert
BEFORE INSERT ON nlp_snapshots
WHEN EXISTS(SELECT 1 FROM nlp_snapshots WHERE account_ref=NEW.account_ref AND snapshot_id=NEW.snapshot_id)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER analytics_capacity_nlp_snapshot_source_pages_no_displacing_insert
BEFORE INSERT ON nlp_snapshot_source_pages
WHEN EXISTS(SELECT 1 FROM nlp_snapshot_source_pages WHERE account_ref=NEW.account_ref AND snapshot_id=NEW.snapshot_id AND ordinal=NEW.ordinal)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER analytics_capacity_nlp_accounts_no_displacing_update
BEFORE UPDATE OF account_ref ON nlp_accounts
WHEN NEW.account_ref IS NOT OLD.account_ref
 AND EXISTS(SELECT 1 FROM nlp_accounts WHERE account_ref=NEW.account_ref)
BEGIN
 SELECT RAISE(ABORT,'capacity_contributor_conflict');
END;

CREATE TRIGGER analytics_capacity_nlp_sources_key_immutable
BEFORE UPDATE OF account_ref,source_ref ON nlp_sources
WHEN NEW.account_ref IS NOT OLD.account_ref OR NEW.source_ref IS NOT OLD.source_ref
BEGIN
 SELECT RAISE(ABORT,'nlp_source_key_immutable');
END;
