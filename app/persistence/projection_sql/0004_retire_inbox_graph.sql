DROP TABLE projection_lpg_edges;
DROP TABLE projection_lpg_nodes;
DROP TABLE projection_message_analysis;

-- A view records unfinished compaction without allocating a storage page.
CREATE VIEW inbox_compaction_pending AS SELECT 1;
