-- Saved report choices have been adopted by 0038. Keep the report, queue,
-- erasure and per-message tables, with their original file identity.
DROP TRIGGER generation_content_projection_store_identity_insert;
DROP TRIGGER generation_content_projection_store_identity_update;
DROP TRIGGER generation_content_projection_store_identity_delete;
DROP TRIGGER generation_content_nlp_erasure_insert;
DROP TRIGGER generation_content_nlp_erasure_update;
DROP TRIGGER generation_content_nlp_erasure_delete;

DROP VIEW selected_analysis_minutes;
DROP VIEW selected_analysis_ranks;
DROP VIEW selected_analysis_relationships;
DROP VIEW selected_analysis_metrics;
DROP VIEW selected_analysis_messages;
DROP VIEW graph_edges;
DROP VIEW graph_nodes;

-- Drop child tables first, keeping foreign key enforcement on throughout.
DROP TABLE analysis_lookup;
DROP TABLE analysis_mentions;
DROP TABLE analysis_concepts;
DROP TABLE analysis_minutes;
DROP TABLE analysis_ranks;
DROP TABLE analysis_relationships;
DROP TABLE analysis_metrics;
DROP TABLE analysis_messages;
DROP TABLE analysis_closures;
DROP TABLE analysis_publications;

DROP TABLE graph_owned_edges;
DROP TABLE graph_owned_nodes;
DROP TABLE graph_algorithm_metrics;
DROP TABLE graph_partition_stats;
DROP TABLE projection_query_metadata;
DROP TABLE analytics_projections;
DROP TABLE projection_generations;
DROP TABLE projection_publication_epochs;
DROP TABLE generation_content_epoch;
