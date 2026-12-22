-- Only sources verified in the active sweep contribute to its totals.
ALTER TABLE nlp_sources ADD COLUMN progress_epoch INTEGER;
ALTER TABLE nlp_accounts ADD COLUMN progress_epoch INTEGER NOT NULL DEFAULT 0;
ALTER TABLE nlp_accounts ADD COLUMN progress_total INTEGER NOT NULL DEFAULT 0 CHECK(progress_total>=0);
ALTER TABLE nlp_accounts ADD COLUMN progress_assessed INTEGER NOT NULL DEFAULT 0 CHECK(progress_assessed>=0);
ALTER TABLE nlp_accounts ADD COLUMN progress_partial INTEGER NOT NULL DEFAULT 0 CHECK(progress_partial>=0);
ALTER TABLE nlp_accounts ADD COLUMN progress_unreadable INTEGER NOT NULL DEFAULT 0 CHECK(progress_unreadable>=0);
ALTER TABLE nlp_accounts ADD COLUMN progress_unknown INTEGER NOT NULL DEFAULT 0 CHECK(progress_unknown>=0);

CREATE VIEW nlp_progress_inputs AS
 SELECT s.account_ref,s.source_ref,0 AS delta,0 AS member,
        CASE j.state WHEN 'abandoned' THEN 'unreadable'
                     WHEN 'done' THEN coalesce(j.mention_outcome,'unknown')
                     ELSE 'pending' END AS outcome
 FROM nlp_sources s JOIN nlp_accounts a USING(account_ref)
 LEFT JOIN nlp_jobs j ON j.account_ref=s.account_ref AND j.source_ref=s.source_ref
     AND j.source_version=s.source_version AND j.selection_epoch=a.selection_epoch
 WHERE a.progress_epoch>0 AND s.progress_epoch=a.progress_epoch AND s.seen_epoch=a.scan_epoch;

CREATE TRIGGER nlp_progress_apply INSTEAD OF INSERT ON nlp_progress_inputs
BEGIN
 UPDATE nlp_accounts SET
   progress_total=progress_total+NEW.member*NEW.delta,
   progress_assessed=progress_assessed+NEW.delta*(i.outcome='assessed'),
   progress_partial=progress_partial+NEW.delta*(i.outcome='partly_read'),
   progress_unreadable=progress_unreadable+NEW.delta*(i.outcome='unreadable'),
   progress_unknown=progress_unknown+NEW.delta*(i.outcome='unknown')
 FROM nlp_progress_inputs i
 WHERE nlp_accounts.account_ref=NEW.account_ref AND i.account_ref=NEW.account_ref AND i.source_ref=NEW.source_ref;
END;

CREATE TRIGGER nlp_progress_change_scope AFTER UPDATE OF selection_epoch,scan_epoch ON nlp_accounts
WHEN (NEW.selection_epoch,NEW.scan_epoch) IS NOT (OLD.selection_epoch,OLD.scan_epoch)
BEGIN
 UPDATE nlp_accounts SET progress_epoch=-abs(progress_epoch) WHERE account_ref=NEW.account_ref;
END;

CREATE TRIGGER nlp_progress_source_insert AFTER INSERT ON nlp_sources
BEGIN
 INSERT INTO nlp_progress_inputs(account_ref,source_ref,delta,member)
 VALUES(NEW.account_ref,NEW.source_ref,1,1);
END;

CREATE TRIGGER nlp_progress_source_delete BEFORE DELETE ON nlp_sources
BEGIN
 INSERT INTO nlp_progress_inputs(account_ref,source_ref,delta,member)
 VALUES(OLD.account_ref,OLD.source_ref,-1,1);
END;

CREATE TRIGGER nlp_progress_source_before BEFORE UPDATE OF source_version,seen_epoch,progress_epoch ON nlp_sources
BEGIN
 INSERT INTO nlp_progress_inputs(account_ref,source_ref,delta,member)
 VALUES(OLD.account_ref,OLD.source_ref,-1,1);
END;

CREATE TRIGGER nlp_progress_source_after AFTER UPDATE OF source_version,seen_epoch,progress_epoch ON nlp_sources
BEGIN
 INSERT INTO nlp_progress_inputs(account_ref,source_ref,delta,member)
 VALUES(NEW.account_ref,NEW.source_ref,1,1);
END;

CREATE TRIGGER nlp_progress_job_insert AFTER INSERT ON nlp_jobs
BEGIN
 INSERT INTO nlp_progress_inputs(account_ref,source_ref,delta,member)
 VALUES(NEW.account_ref,NEW.source_ref,1,0);
END;

CREATE TRIGGER nlp_progress_job_delete BEFORE DELETE ON nlp_jobs
BEGIN
 INSERT INTO nlp_progress_inputs(account_ref,source_ref,delta,member)
 VALUES(OLD.account_ref,OLD.source_ref,-1,0);
END;

CREATE TRIGGER nlp_progress_job_before BEFORE UPDATE OF account_ref,source_ref,source_version,selection_epoch,state,mention_outcome ON nlp_jobs
BEGIN
 INSERT INTO nlp_progress_inputs(account_ref,source_ref,delta,member)
 VALUES(OLD.account_ref,OLD.source_ref,-1,0);
END;

CREATE TRIGGER nlp_progress_job_after AFTER UPDATE OF account_ref,source_ref,source_version,selection_epoch,state,mention_outcome ON nlp_jobs
BEGIN
 INSERT INTO nlp_progress_inputs(account_ref,source_ref,delta,member)
 VALUES(NEW.account_ref,NEW.source_ref,1,0);
END;
