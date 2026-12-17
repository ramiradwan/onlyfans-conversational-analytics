INSERT INTO projection_publication_epochs
    (publication_epoch,scheduler_owner_id,scheduler_capability_digest,state,opened_at)
VALUES (:epoch,:owner,:capability,'open',:now);

INSERT INTO projection_generations (
    generation_id,creator_account_id,status,schema_version,build_version,
    canonical_revision,canonical_content_digest,canonical_high_water_json,
    pipeline_revision,pipeline_config_digest,pipeline_identity_digest,
    projection_digest,graph_digest,node_count,edge_count,publication_epoch,owner_id,owner_pid,
    owner_process_started_at,owner_instance_nonce,owner_capability_digest,lease_expires_at,started_at
) VALUES (
    :generation,:account,'building',3,'fixture',:revision,:identity,'{}',
    :pipeline,:configuration,:pipeline_identity,:projection,:graph,:nodes,:edges,:epoch,:owner,:pid,
    :process_start,:nonce,:capability,:now,:now
);

INSERT INTO analytics_projections
    (generation_id,creator_account_id,source_revision,pipeline_revision,pipeline_config_digest,content_digest,document_json)
SELECT :generation,:account,:revision,:pipeline,:configuration,:projection,:document
WHERE :document IS NOT NULL;

INSERT INTO graph_partition_stats (generation_id,creator_account_id,source_revision,node_count,edge_count,graph_digest)
SELECT :generation,:account,:revision,:nodes,:edges,:graph WHERE :document IS NOT NULL;

WITH RECURSIVE buckets(n) AS (SELECT 0 UNION ALL SELECT n+1 FROM buckets WHERE n+1<:blocks)
INSERT INTO graph_segments (creator_account_id,segment_id,kind,bucket,content_digest,sealed)
SELECT :account, printf('00000000-0000-0000-0000-%012x',n), 'node', printf('%02x',n), :digest, 0
FROM buckets;

INSERT INTO graph_segments (creator_account_id,segment_id,kind,bucket,content_digest,sealed)
VALUES (:account,'10000000-0000-0000-0000-000000000000','edge','00',:digest,0);

INSERT INTO generation_graph_segments (generation_id,creator_account_id,kind,bucket,segment_id)
SELECT :generation,creator_account_id,kind,bucket,segment_id
FROM graph_segments WHERE creator_account_id=:account;

INSERT INTO graph_node_content VALUES (:account,:node_id,'participant',NULL,'{"role":"creator"}',:digest);
INSERT INTO graph_edge_content VALUES (:account,:edge_id,:node_id,:node_id,'participates_in',NULL,NULL,'{}',:digest);
INSERT INTO graph_membership_pages VALUES
    (:account,'20000000-0000-0000-0000-000000000000','node','000',0),
    (:account,'30000000-0000-0000-0000-000000000000','edge','000',0);
INSERT INTO graph_segment_membership_pages VALUES
    (:account,'00000000-0000-0000-0000-000000000000','node','000','20000000-0000-0000-0000-000000000000'),
    (:account,'10000000-0000-0000-0000-000000000000','edge','000','30000000-0000-0000-0000-000000000000');
INSERT INTO graph_membership_nodes VALUES (:account,'20000000-0000-0000-0000-000000000000',:node_id,:digest);
INSERT INTO graph_membership_edges VALUES (:account,'30000000-0000-0000-0000-000000000000',:edge_id,:digest);
UPDATE graph_membership_pages SET sealed=1 WHERE creator_account_id=:account;

INSERT INTO conversation_fragments VALUES (:generation,:account,:chat,:identity,:configuration,
    json_object('account_ref',:account,'conversation_ref',:chat,'input_digest',:identity,'config_digest',:configuration),:digest);
INSERT INTO conversation_page_sets
SELECT :generation,:account,chat,:identity,:configuration,
    json_object('account_ref',:account,'conversation_ref',chat,'input_digest',:identity,'config_digest',:configuration),:digest
FROM (SELECT :chat AS chat UNION ALL SELECT :second_chat);
INSERT INTO conversation_owned_pages VALUES (:generation,:account,:chat,0,'message',x'00');
INSERT INTO conversation_page_content VALUES (:account,:digest,'message',x'00');
INSERT INTO conversation_page_refs VALUES (:generation,:account,:second_chat,0,:digest);

INSERT INTO enrichment_owned_records VALUES (:generation,:account,'sha256:' || :digest,:now,
    json_object('key',json_object('account_ref',:account)),:digest);
INSERT INTO enrichment_content VALUES (:account,:digest,json_object('key',json_object('account_ref',:account)));
INSERT INTO enrichment_refs VALUES (:generation,:account,'sha256:' || printf('%064x',1),:now,:digest);

INSERT INTO conversation_graph_units
    (creator_account_id,unit_id,graph_digest,node_count,edge_count,node_ids,edge_ids)
VALUES (:account,:digest,:graph,1,1,x'00',x'00');
INSERT INTO conversation_graph_refs VALUES (:generation,:account,:chat,:identity,:configuration,
    :now,:now,:participant,:now,:now,:digest);
INSERT INTO conversation_enrichment_units VALUES (:account,:digest,1,:now,:now,'{}',0,'0','1',0,'0','1',0,'0','1',
    :digest,:digest,x'00',x'00');
INSERT INTO conversation_enrichment_refs VALUES (:generation,:account,:chat,0,:identity,:configuration,:now,:now,:digest);

-- Opaque placeholder payloads are discarded without decoding.
INSERT INTO graph_segment_chunks
    (creator_account_id,segment_id,kind,record_count,canonical_bytes,canonical_digest)
SELECT creator_account_id,segment_id,kind,1,zeroblob(:block_bytes),:digest
FROM graph_segments WHERE creator_account_id=:account;

UPDATE graph_segments SET sealed=1 WHERE creator_account_id=:account;
UPDATE projection_generations SET status='validated',validated_at=:now WHERE generation_id=:generation;
UPDATE projection_generations SET status='activation_pending',activation_intent_id=:intent,witness_sequence=:witness
WHERE generation_id=:generation;
UPDATE projection_generations SET status='active',activated_at=:now WHERE generation_id=:generation;
