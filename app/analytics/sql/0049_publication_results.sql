-- Read results are part of the selected generation and leave with it.
ALTER TABLE analysis_publications ADD COLUMN window_totals TEXT;
ALTER TABLE analysis_publications ADD COLUMN reply_index BLOB;
CREATE TRIGGER analysis_results_empty BEFORE INSERT ON analysis_publications
WHEN NEW.window_totals IS NOT NULL OR NEW.reply_index IS NOT NULL
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;

-- Preserve the activation transition for every pre-existing column.
DROP TRIGGER analysis_publications_seal;
CREATE TRIGGER analysis_publications_seal BEFORE UPDATE OF
    seq,generation_id,creator_account_id,basis,retention_cutoff,published ON analysis_publications
WHEN OLD.published OR NOT NEW.published OR NEW.basis<>OLD.seq OR NEW.seq<>OLD.seq
 OR NEW.generation_id<>OLD.generation_id OR NEW.creator_account_id<>OLD.creator_account_id
 OR NEW.retention_cutoff<>OLD.retention_cutoff
 OR NOT EXISTS(SELECT 1 FROM projection_generations WHERE generation_id=OLD.generation_id AND status='active')
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;

CREATE TRIGGER analysis_results_once BEFORE UPDATE OF window_totals,reply_index ON analysis_publications
WHEN OLD.published OR NEW.published OR OLD.window_totals IS NOT NULL OR OLD.reply_index IS NOT NULL
 OR NEW.window_totals IS NULL OR NOT json_valid(NEW.window_totals)
 OR NOT EXISTS(SELECT 1 FROM projection_generations WHERE generation_id=OLD.generation_id AND status='building')
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
