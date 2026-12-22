CREATE TABLE inbox_coverage_counts (
    creator_account_id TEXT NOT NULL,
    generation_id TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0 CHECK(total >= 0),
    complete INTEGER NOT NULL DEFAULT 0 CHECK(complete BETWEEN 0 AND total),
    PRIMARY KEY (creator_account_id, generation_id),
    FOREIGN KEY (creator_account_id, generation_id) REFERENCES coverage_generations ON DELETE CASCADE
);

INSERT INTO inbox_coverage_counts
SELECT creator_account_id, generation_id, count(*),
       sum(history_started_at IS NOT NULL AND head_reconciled_through IS NOT NULL)
FROM coverage_members GROUP BY creator_account_id, generation_id;

CREATE TRIGGER inbox_member_insert AFTER INSERT ON coverage_members
BEGIN
    INSERT INTO inbox_coverage_counts VALUES (NEW.creator_account_id, NEW.generation_id, 1,
        NEW.history_started_at IS NOT NULL AND NEW.head_reconciled_through IS NOT NULL)
    ON CONFLICT(creator_account_id,generation_id) DO UPDATE SET total=total+1,complete=complete+excluded.complete;
END;

CREATE TRIGGER inbox_member_delete AFTER DELETE ON coverage_members
BEGIN
    UPDATE inbox_coverage_counts SET total=total-1,
        complete=complete-(OLD.history_started_at IS NOT NULL AND OLD.head_reconciled_through IS NOT NULL)
    WHERE creator_account_id=OLD.creator_account_id AND generation_id=OLD.generation_id;
END;

CREATE TRIGGER inbox_member_update AFTER UPDATE ON coverage_members
BEGIN
    UPDATE inbox_coverage_counts SET total=total-1,
        complete=complete-(OLD.history_started_at IS NOT NULL AND OLD.head_reconciled_through IS NOT NULL)
    WHERE creator_account_id=OLD.creator_account_id AND generation_id=OLD.generation_id;
    INSERT INTO inbox_coverage_counts VALUES (NEW.creator_account_id, NEW.generation_id, 1,
        NEW.history_started_at IS NOT NULL AND NEW.head_reconciled_through IS NOT NULL)
    ON CONFLICT(creator_account_id,generation_id) DO UPDATE SET total=total+1,complete=complete+excluded.complete;
END;
