-- The existing generation owns these facts and retires them with its block selection.
ALTER TABLE generation_analysis_blocks ADD COLUMN question_facts TEXT
    CHECK(question_facts IS NULL OR (json_valid(question_facts) AND length(question_facts)<=131072));
ALTER TABLE nlp_report_state ADD COLUMN source_cut TEXT
    CHECK(source_cut IS NULL OR json_valid(source_cut));
DROP INDEX nlp_report_sources_conversation;
CREATE INDEX nlp_report_sources_conversation ON nlp_report_sources(account_ref,conversation_id,sent_at);
