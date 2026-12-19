-- A missing slot starts without read authority. Keep any prior read revision.
CREATE TEMP TABLE inbox_seed AS
SELECT source.creator_account_id,source.projection_slot AS source_slot,
       1-source.projection_slot AS target_slot,COALESCE(standby.read_revision,0) AS prior_read
FROM projection_accounts AS source
JOIN projection_analytics AS totals USING(creator_account_id,projection_slot)
LEFT JOIN projection_accounts AS standby
  ON standby.creator_account_id=source.creator_account_id
 AND standby.projection_slot<>source.projection_slot
WHERE NOT EXISTS (
    SELECT 1 FROM projection_analytics AS other
    WHERE other.creator_account_id=source.creator_account_id
      AND other.projection_slot<>source.projection_slot
);

-- Earlier scoped deletions left an incomplete standby without totals.
DELETE FROM projection_work_applied WHERE (creator_account_id,projection_slot) IN (
    SELECT creator_account_id,target_slot FROM inbox_seed
);
DELETE FROM projection_accounts WHERE (creator_account_id,projection_slot) IN (
    SELECT creator_account_id,target_slot FROM inbox_seed
);

INSERT INTO projection_accounts
SELECT a.creator_account_id,s.target_slot,'standby:'||a.generation_id,a.projected_revision,
       s.prior_read,a.generated_at,a.status
FROM inbox_seed AS s JOIN projection_accounts AS a USING(creator_account_id)
WHERE a.projection_slot=s.source_slot;

INSERT INTO conversation_summaries
SELECT a.creator_account_id,s.target_slot,conversation_id,document_json
FROM inbox_seed AS s JOIN conversation_summaries AS a USING(creator_account_id)
WHERE a.projection_slot=s.source_slot;

INSERT INTO projection_messages
SELECT a.creator_account_id,s.target_slot,conversation_id,message_id,text,sent_at,direction,sentiment
FROM inbox_seed AS s JOIN projection_messages AS a USING(creator_account_id)
WHERE a.projection_slot=s.source_slot;

INSERT INTO projection_message_analysis
SELECT a.creator_account_id,s.target_slot,conversation_id,message_id,source_hash,analysis_status,sentiment,analyzer_id,document_json
FROM inbox_seed AS s JOIN projection_message_analysis AS a USING(creator_account_id)
WHERE a.projection_slot=s.source_slot;

INSERT INTO projection_lpg_nodes
SELECT a.creator_account_id,s.target_slot,conversation_id,node_id,node_kind,entity_id,document_json
FROM inbox_seed AS s JOIN projection_lpg_nodes AS a USING(creator_account_id)
WHERE a.projection_slot=s.source_slot;

INSERT INTO projection_lpg_edges
SELECT a.creator_account_id,s.target_slot,conversation_id,edge_id,source_node_id,target_node_id,relationship,document_json
FROM inbox_seed AS s JOIN projection_lpg_edges AS a USING(creator_account_id)
WHERE a.projection_slot=s.source_slot;

INSERT INTO projection_analytics
SELECT a.creator_account_id,s.target_slot,document_json
FROM inbox_seed AS s JOIN projection_analytics AS a USING(creator_account_id)
WHERE a.projection_slot=s.source_slot;

INSERT INTO projection_work_applied
SELECT a.creator_account_id,s.target_slot,work_id,applied_at
FROM inbox_seed AS s JOIN projection_work_applied AS a USING(creator_account_id)
WHERE a.projection_slot=s.source_slot;

DROP TABLE inbox_seed;
