DROP INDEX nlp_sources_scan_lane;
DROP INDEX nlp_jobs_record;

-- DROP COLUMN rewrites the table and removes the column's own check.
ALTER TABLE nlp_sources DROP COLUMN read_metadata;
ALTER TABLE nlp_jobs DROP COLUMN record_digest;
