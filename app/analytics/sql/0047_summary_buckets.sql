-- The metric interval also owns its UTC window contributions.
ALTER TABLE analysis_metrics ADD COLUMN summary TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(summary));
UPDATE analysis_metrics SET summary=summary_buckets(row_id);
CREATE TRIGGER analysis_summary_immutable BEFORE UPDATE OF summary ON analysis_metrics
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;

-- A rowid alias must not move an interval or detach its dependent records.
CREATE TRIGGER analysis_messages_identity BEFORE UPDATE ON analysis_messages
WHEN NEW.row_id<>OLD.row_id
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
CREATE TRIGGER analysis_metrics_identity BEFORE UPDATE ON analysis_metrics
WHEN NEW.row_id<>OLD.row_id
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
CREATE TRIGGER analysis_relationships_identity BEFORE UPDATE ON analysis_relationships
WHEN NEW.row_id<>OLD.row_id
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
CREATE TRIGGER analysis_ranks_identity BEFORE UPDATE ON analysis_ranks
WHEN NEW.row_id<>OLD.row_id
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
CREATE TRIGGER analysis_concepts_identity BEFORE UPDATE ON analysis_concepts
WHEN NEW.concept_id<>OLD.concept_id
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
CREATE TRIGGER analysis_publications_identity BEFORE UPDATE ON analysis_publications
WHEN NEW.seq<>OLD.seq OR (NEW.published AND NOT OLD.published AND OLD.seq<=OLD.basis)
BEGIN SELECT RAISE(ABORT,'analysis_sequence_invalid'); END;
