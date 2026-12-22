-- A private NULL closes a minute without a replacement. Only live bytes
-- enter the published selection, on the same basis as the message versions.
CREATE TABLE analysis_minutes (
    creator_account_id TEXT NOT NULL,
    conversation_ref BLOB NOT NULL CHECK(length(conversation_ref)=32),
    minute TEXT NOT NULL CHECK(length(minute)=16),
    valid_from INTEGER NOT NULL,
    valid_to INTEGER CHECK(valid_to>=valid_from),
    bucket TEXT CHECK(bucket IS NOT NULL OR valid_to IS valid_from),
    PRIMARY KEY (creator_account_id,conversation_ref,minute,valid_from)
) STRICT, WITHOUT ROWID;
CREATE UNIQUE INDEX analysis_minutes_live ON analysis_minutes(creator_account_id,conversation_ref,minute)
    WHERE valid_to IS NULL;
CREATE INDEX analysis_minutes_start ON analysis_minutes(valid_from,valid_to);
CREATE INDEX analysis_minutes_end ON analysis_minutes(creator_account_id,valid_to) WHERE valid_to IS NOT NULL;

CREATE VIEW selected_analysis_minutes AS
 SELECT p.generation_id,m.* FROM analysis_publications p JOIN analysis_minutes m USING(creator_account_id)
 WHERE m.bucket IS NOT NULL AND ((m.valid_from=p.seq AND m.valid_to=p.seq AND p.published=0)
 OR (m.valid_from<=p.basis AND (m.valid_to IS NULL OR p.basis<m.valid_to)
   AND (p.published OR NOT EXISTS(SELECT 1 FROM analysis_minutes x
         WHERE x.creator_account_id=m.creator_account_id AND x.conversation_ref=m.conversation_ref
           AND x.minute=m.minute AND x.valid_from=p.seq))));

CREATE TRIGGER analysis_minutes_insert_guard BEFORE INSERT ON analysis_minutes
WHEN NEW.valid_to IS NOT NEW.valid_from OR EXISTS(SELECT 1 FROM analysis_minutes
    WHERE creator_account_id=NEW.creator_account_id AND conversation_ref=NEW.conversation_ref
      AND minute=NEW.minute AND valid_from=NEW.valid_from)
 OR NOT EXISTS(SELECT 1 FROM analysis_publications p JOIN projection_generations g USING(generation_id,creator_account_id)
    JOIN projection_publication_epochs e USING(publication_epoch)
    WHERE p.seq=NEW.valid_from AND p.creator_account_id=NEW.creator_account_id AND p.published=0
      AND g.status='building' AND e.state='open')
 OR (NEW.bucket IS NULL AND NOT EXISTS(SELECT 1 FROM analysis_minutes
    WHERE creator_account_id=NEW.creator_account_id AND conversation_ref=NEW.conversation_ref
      AND minute=NEW.minute AND valid_to IS NULL))
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;
CREATE TRIGGER analysis_minutes_immutable BEFORE UPDATE OF
    creator_account_id,conversation_ref,minute,valid_from,bucket ON analysis_minutes
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
CREATE TRIGGER analysis_minutes_interval BEFORE UPDATE OF valid_to ON analysis_minutes
WHEN NOT EXISTS(SELECT 1 FROM analysis_publications p JOIN projection_generations g USING(generation_id,creator_account_id)
 WHERE p.creator_account_id=OLD.creator_account_id AND g.status='active' AND p.published=1 AND
 ((OLD.valid_from=p.seq AND OLD.valid_to=p.seq AND NEW.valid_to IS NULL)
 OR (OLD.valid_to IS NULL AND NEW.valid_to=p.seq AND EXISTS(SELECT 1 FROM analysis_minutes
     WHERE creator_account_id=OLD.creator_account_id AND conversation_ref=OLD.conversation_ref
       AND minute=OLD.minute AND valid_from=p.seq AND valid_to=p.seq))))
BEGIN SELECT RAISE(ABORT,'analysis_interval_invalid'); END;
CREATE TRIGGER analysis_minutes_delete_guard BEFORE DELETE ON analysis_minutes
WHEN EXISTS(SELECT 1 FROM analysis_publications p WHERE p.creator_account_id=OLD.creator_account_id
 AND ((p.basis>=OLD.valid_from AND (OLD.valid_to IS NULL OR p.basis<OLD.valid_to))
 OR (p.seq=OLD.valid_from AND OLD.valid_from=OLD.valid_to AND (p.published=0 OR OLD.bucket IS NOT NULL))))
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;

CREATE TRIGGER analysis_minutes_publish AFTER UPDATE OF published ON analysis_publications
WHEN NEW.published=1 AND OLD.published=0
BEGIN
    UPDATE analysis_minutes SET valid_to=NEW.seq
      WHERE valid_to IS NULL AND (creator_account_id,conversation_ref,minute) IN (
        SELECT creator_account_id,conversation_ref,minute FROM analysis_minutes
        WHERE valid_from=NEW.seq AND valid_to=NEW.seq);
    DELETE FROM analysis_minutes WHERE valid_from=NEW.seq AND valid_to=NEW.seq AND bucket IS NULL;
    UPDATE analysis_minutes SET valid_to=NULL WHERE valid_from=NEW.seq AND valid_to=NEW.seq;
END;

CREATE TRIGGER analysis_minutes_collect AFTER DELETE ON analysis_publications
BEGIN
    DELETE FROM analysis_minutes WHERE valid_from=OLD.seq AND valid_to=OLD.seq;
    DELETE FROM analysis_minutes WHERE creator_account_id=OLD.creator_account_id
      AND valid_from<=OLD.basis AND valid_to>OLD.basis
      AND NOT EXISTS (SELECT 1 FROM analysis_publications p
          WHERE p.creator_account_id=OLD.creator_account_id
            AND p.basis>=analysis_minutes.valid_from AND p.basis<analysis_minutes.valid_to);
    DELETE FROM analysis_minutes WHERE +creator_account_id=OLD.creator_account_id AND +valid_to IS NULL
      AND valid_from<=OLD.basis AND valid_from>coalesce((SELECT max(basis) FROM analysis_publications
          WHERE creator_account_id=OLD.creator_account_id),0);
END;

CREATE TRIGGER generation_content_analysis_minutes_insert AFTER INSERT ON analysis_minutes
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_minutes_update AFTER UPDATE ON analysis_minutes
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_minutes_delete AFTER DELETE ON analysis_minutes
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
