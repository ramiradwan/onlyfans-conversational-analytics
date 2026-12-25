-- A reader in another file stores a revision with its mark. An older copy of this file
-- reaches the same revision again, but with another mark. The last 20,000 revisions keep
-- theirs. A reader that is further behind compares everything.
CREATE TABLE canonical_revision_marks (
    creator_account_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    mark BLOB NOT NULL CHECK (length(mark)=16),
    PRIMARY KEY (creator_account_id, revision)
) WITHOUT ROWID;

INSERT INTO canonical_revision_marks SELECT creator_account_id,canonical_revision,randomblob(16) FROM account_heads;

-- Change locations up to this revision may be gone. The entry counts only within its epoch.
CREATE TABLE canonical_consumed_locations (
    creator_account_id TEXT PRIMARY KEY,
    epoch BLOB NOT NULL,
    revision INTEGER NOT NULL
) WITHOUT ROWID;

INSERT INTO canonical_consumed_locations
SELECT creator_account_id,epoch,canonical_revision FROM canonical_change_epochs JOIN account_heads USING (creator_account_id);

CREATE TRIGGER canonical_revision_mark_insert AFTER INSERT ON account_heads
BEGIN
    INSERT INTO canonical_revision_marks VALUES (NEW.creator_account_id,NEW.canonical_revision,randomblob(16))
    ON CONFLICT DO UPDATE SET mark=excluded.mark;
END;

CREATE TRIGGER canonical_revision_mark_update AFTER UPDATE OF creator_account_id,canonical_revision ON account_heads
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id OR NEW.canonical_revision IS NOT OLD.canonical_revision
BEGIN
    DELETE FROM canonical_revision_marks
    WHERE creator_account_id=NEW.creator_account_id AND revision<=NEW.canonical_revision-20000;
    INSERT INTO canonical_revision_marks VALUES (NEW.creator_account_id,NEW.canonical_revision,randomblob(16))
    ON CONFLICT DO UPDATE SET mark=excluded.mark;
END;

CREATE TRIGGER canonical_revision_mark_rename AFTER UPDATE OF creator_account_id ON account_heads
WHEN NEW.creator_account_id IS NOT OLD.creator_account_id
BEGIN
    DELETE FROM canonical_revision_marks WHERE creator_account_id=OLD.creator_account_id;
    DELETE FROM canonical_consumed_locations WHERE creator_account_id=OLD.creator_account_id;
END;

CREATE TRIGGER canonical_revision_mark_delete AFTER DELETE ON account_heads
BEGIN
    DELETE FROM canonical_revision_marks WHERE creator_account_id=OLD.creator_account_id;
    DELETE FROM canonical_consumed_locations WHERE creator_account_id=OLD.creator_account_id;
END;

-- The condition and the revisions are those of canonical_change_consume_locations.
CREATE TRIGGER canonical_consumed_locations_note
AFTER UPDATE OF state ON analytics_projection_activation_intents
WHEN NEW.state='completed' OR (OLD.state='completed' AND NOT EXISTS (
    SELECT 1 FROM analytics_projection_activation_intents
    WHERE creator_account_id=NEW.creator_account_id AND witness_sequence>NEW.witness_sequence
      AND state IN ('reserved','completed')
))
BEGIN
    INSERT INTO canonical_consumed_locations
    SELECT creator_account_id,epoch,CASE NEW.state WHEN 'cancelled' THEN canonical_revision
        ELSE min(canonical_revision,NEW.canonical_revision) END
    FROM canonical_change_epochs JOIN account_heads USING (creator_account_id)
    WHERE creator_account_id=NEW.creator_account_id
    ON CONFLICT DO UPDATE SET
        revision=CASE WHEN epoch=excluded.epoch THEN max(revision,excluded.revision) ELSE excluded.revision END,
        epoch=excluded.epoch;
END;
