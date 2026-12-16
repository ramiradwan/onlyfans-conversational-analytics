CREATE TRIGGER analysis_layout_conversation_graph_refs BEFORE INSERT ON conversation_graph_refs
WHEN EXISTS(SELECT 1 FROM projection_generations
    WHERE generation_id=NEW.generation_id AND graph_layout='analysis')
BEGIN SELECT RAISE(ABORT,'analysis_layout_invalid'); END;

CREATE TRIGGER analysis_layout_conversation_enrichment_refs BEFORE INSERT ON conversation_enrichment_refs
WHEN EXISTS(SELECT 1 FROM projection_generations
    WHERE generation_id=NEW.generation_id AND graph_layout='analysis')
BEGIN SELECT RAISE(ABORT,'analysis_layout_invalid'); END;

CREATE TRIGGER analysis_layout_conversation_page_sets BEFORE INSERT ON conversation_page_sets
WHEN EXISTS(SELECT 1 FROM projection_generations
    WHERE generation_id=NEW.generation_id AND graph_layout='analysis')
BEGIN SELECT RAISE(ABORT,'analysis_layout_invalid'); END;

CREATE TRIGGER analysis_layout_conversation_fragments BEFORE INSERT ON conversation_fragments
WHEN EXISTS(SELECT 1 FROM projection_generations
    WHERE generation_id=NEW.generation_id AND graph_layout='analysis')
BEGIN SELECT RAISE(ABORT,'analysis_layout_invalid'); END;

CREATE TRIGGER analysis_layout_enrichment_refs BEFORE INSERT ON enrichment_refs
WHEN EXISTS(SELECT 1 FROM projection_generations
    WHERE generation_id=NEW.generation_id AND graph_layout='analysis')
BEGIN SELECT RAISE(ABORT,'analysis_layout_invalid'); END;

CREATE TRIGGER analysis_layout_enrichment_owned_records BEFORE INSERT ON enrichment_owned_records
WHEN EXISTS(SELECT 1 FROM projection_generations
    WHERE generation_id=NEW.generation_id AND graph_layout='analysis')
BEGIN SELECT RAISE(ABORT,'analysis_layout_invalid'); END;
