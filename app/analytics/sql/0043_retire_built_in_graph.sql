CREATE TEMP TABLE retiring_built_in_graphs (
    generation_id TEXT PRIMARY KEY
) WITHOUT ROWID;

INSERT INTO retiring_built_in_graphs
SELECT g.generation_id
FROM projection_generations AS g
JOIN (
    SELECT generation_id FROM generation_graph_segments
    UNION
    SELECT r.generation_id FROM conversation_enrichment_refs AS r
    JOIN analytics_projections AS p USING(generation_id,creator_account_id)
    WHERE json_array_length(p.document_json,'$.message_enrichments')=0
      AND json_extract(p.document_json,'$.creator_metrics.message_count')>0
) USING(generation_id)
WHERE NOT EXISTS (SELECT 1 FROM graph_owned_nodes WHERE generation_id=g.generation_id)
  AND NOT EXISTS (SELECT 1 FROM graph_owned_edges WHERE generation_id=g.generation_id);

CREATE TEMP TABLE retirement_guard (
    mixed_analysis INTEGER CHECK (mixed_analysis=0)
);
INSERT INTO retirement_guard
SELECT EXISTS(
    SELECT 1 FROM projection_generations JOIN retiring_built_in_graphs USING(generation_id)
    WHERE graph_layout='analysis'
);
DROP TABLE retirement_guard;

DROP TRIGGER conversation_fragments_retired_cleanup;
DROP TRIGGER graph_generation_segments_sealed;
DROP TRIGGER graph_owned_node_layout;
DROP TRIGGER graph_owned_edge_layout;
DROP TRIGGER conversation_page_sets_retired_cleanup;
DROP TRIGGER enrichment_reuse_retired_cleanup;
DROP TRIGGER conversation_graph_refs_retired_cleanup;
DROP TRIGGER conversation_enrichment_refs_retired_cleanup;

DROP VIEW graph_edges;
DROP VIEW graph_nodes;
DROP VIEW graph_segment_edges;
DROP VIEW graph_segment_nodes;
DROP VIEW enrichment_reuse;
DROP VIEW conversation_pages;
DROP TABLE generation_graph_segments;
DROP TABLE graph_segment_chunks;
DROP TABLE graph_segment_membership_pages;
DROP TABLE graph_membership_edges;
DROP TABLE graph_membership_nodes;
DROP TABLE graph_membership_pages;
DROP TABLE graph_segments;
DROP TABLE graph_edge_content;
DROP TABLE graph_node_content;
DROP TABLE graph_node_identities;

DROP TABLE conversation_graph_refs;
DROP TABLE conversation_graph_units;
DROP TABLE conversation_enrichment_refs;
DROP TABLE conversation_enrichment_units;
DROP TABLE enrichment_refs;
DROP TABLE enrichment_owned_records;
DROP TABLE enrichment_content;
DROP TABLE conversation_fragments;
DROP TABLE conversation_page_refs;
DROP TABLE conversation_owned_pages;
DROP TABLE conversation_page_sets;
DROP TABLE conversation_page_content;
DROP TABLE generation_content_bulk_cleanup;

CREATE VIEW graph_nodes AS
SELECT generation_id,creator_account_id,node_id,kind,occurred_at,properties_json FROM graph_owned_nodes;

CREATE TRIGGER graph_node_view_insert INSTEAD OF INSERT ON graph_nodes
BEGIN
    INSERT INTO graph_owned_nodes(generation_id,creator_account_id,node_id,kind,occurred_at,properties_json)
    VALUES(NEW.generation_id,NEW.creator_account_id,NEW.node_id,NEW.kind,NEW.occurred_at,NEW.properties_json);
END;

CREATE TRIGGER graph_node_view_update INSTEAD OF UPDATE ON graph_nodes
BEGIN
    UPDATE graph_owned_nodes SET generation_id=NEW.generation_id,creator_account_id=NEW.creator_account_id,
        node_id=NEW.node_id,kind=NEW.kind,occurred_at=NEW.occurred_at,properties_json=NEW.properties_json
    WHERE generation_id=OLD.generation_id AND creator_account_id=OLD.creator_account_id AND node_id=OLD.node_id;
END;

CREATE TRIGGER graph_node_view_delete INSTEAD OF DELETE ON graph_nodes
BEGIN
    DELETE FROM graph_owned_nodes
    WHERE generation_id=OLD.generation_id AND creator_account_id=OLD.creator_account_id AND node_id=OLD.node_id;
END;

CREATE VIEW graph_edges AS
SELECT generation_id,creator_account_id,edge_id,source_id,target_id,relation,occurred_at,sequence,properties_json
FROM graph_owned_edges;

CREATE TRIGGER graph_edge_view_insert INSTEAD OF INSERT ON graph_edges
BEGIN
    INSERT INTO graph_owned_edges(generation_id,creator_account_id,edge_id,source_id,target_id,relation,occurred_at,sequence,properties_json)
    VALUES(NEW.generation_id,NEW.creator_account_id,NEW.edge_id,NEW.source_id,NEW.target_id,NEW.relation,NEW.occurred_at,NEW.sequence,NEW.properties_json);
END;

CREATE TRIGGER graph_edge_view_update INSTEAD OF UPDATE ON graph_edges
BEGIN
    UPDATE graph_owned_edges SET generation_id=NEW.generation_id,creator_account_id=NEW.creator_account_id,
        edge_id=NEW.edge_id,source_id=NEW.source_id,target_id=NEW.target_id,relation=NEW.relation,
        occurred_at=NEW.occurred_at,sequence=NEW.sequence,properties_json=NEW.properties_json
    WHERE generation_id=OLD.generation_id AND creator_account_id=OLD.creator_account_id AND edge_id=OLD.edge_id;
END;

CREATE TRIGGER graph_edge_view_delete INSTEAD OF DELETE ON graph_edges
BEGIN
    DELETE FROM graph_owned_edges
    WHERE generation_id=OLD.generation_id AND creator_account_id=OLD.creator_account_id AND edge_id=OLD.edge_id;
END;

UPDATE projection_generations
SET status='retired', retired_at=COALESCE(activated_at,validated_at,started_at)
WHERE generation_id IN (SELECT generation_id FROM retiring_built_in_graphs) AND status<>'retired';
DELETE FROM graph_owned_edges WHERE generation_id IN (SELECT generation_id FROM retiring_built_in_graphs);
DELETE FROM graph_owned_nodes WHERE generation_id IN (SELECT generation_id FROM retiring_built_in_graphs);
DELETE FROM projection_generations WHERE generation_id IN (SELECT generation_id FROM retiring_built_in_graphs);
DROP TABLE retiring_built_in_graphs;
