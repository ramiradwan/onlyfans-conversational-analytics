-- Extend sealed totals in place, retaining the generation and its reply index.
DROP TRIGGER analysis_results_once;
UPDATE analysis_publications
 SET window_totals=conversation_totals(generation_id,creator_account_id,window_totals)
 WHERE window_totals IS NOT NULL AND json_array_length(window_totals)=9;

CREATE TRIGGER analysis_results_once BEFORE UPDATE OF window_totals,reply_index ON analysis_publications
WHEN OLD.published OR NEW.published OR OLD.window_totals IS NOT NULL OR OLD.reply_index IS NOT NULL
 OR NEW.window_totals IS NULL OR NOT json_valid(NEW.window_totals)
 OR NOT EXISTS(SELECT 1 FROM projection_generations WHERE generation_id=OLD.generation_id AND status='building')
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
