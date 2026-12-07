-- Preview intents of one installation in job order. Other intents are not in
-- this index, so the pending preview read walks previews only.
CREATE INDEX text_analysis_intents_preview ON text_analysis_intents(installation_id,job_id)
WHERE authority_kind='preview';
