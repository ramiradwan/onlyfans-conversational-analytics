ALTER TABLE projection_generations ADD COLUMN graph_layout TEXT NOT NULL DEFAULT 'graph'
 CHECK(graph_layout IN ('graph','analysis'));
ALTER TABLE projection_generations ADD COLUMN analysis_selection_digest BLOB
 CHECK(analysis_selection_digest IS NULL OR (graph_layout='analysis'
    AND typeof(analysis_selection_digest)='blob' AND length(analysis_selection_digest)=32));

CREATE TABLE analysis_blocks (
    block_id INTEGER PRIMARY KEY,
    owner_generation TEXT NOT NULL,
    creator_account_id TEXT NOT NULL,
    conversation_ref BLOB NOT NULL CHECK(length(conversation_ref)=32),
    digest BLOB NOT NULL CHECK(length(digest)=32),
    schema_version INTEGER NOT NULL CHECK(schema_version=1),
    message_count INTEGER NOT NULL CHECK(message_count BETWEEN 0 AND 256),
    mention_count INTEGER NOT NULL CHECK(mention_count>=0),
    fact_bytes INTEGER NOT NULL CHECK(fact_bytes BETWEEN 0 AND 1048576),
    first_sent_at TEXT,
    last_sent_at TEXT,
    UNIQUE(creator_account_id,digest),
    UNIQUE(block_id,creator_account_id,conversation_ref),
    CHECK((message_count=0 AND first_sent_at IS NULL AND last_sent_at IS NULL)
        OR (message_count>0 AND first_sent_at IS NOT NULL AND last_sent_at>=first_sent_at))
) STRICT;

CREATE TABLE generation_analysis_blocks (
    generation_id TEXT NOT NULL,
    creator_account_id TEXT NOT NULL,
    conversation_ref BLOB NOT NULL CHECK(length(conversation_ref)=32),
    conversation_ordinal INTEGER NOT NULL CHECK(conversation_ordinal>=0),
    participant_ref BLOB NOT NULL CHECK(length(participant_ref)=32),
    conversation_prefix BLOB NOT NULL CHECK(length(conversation_prefix)=8),
    participant_prefix BLOB NOT NULL CHECK(length(participant_prefix)=8),
    started_at TEXT,
    input_digest BLOB NOT NULL CHECK(length(input_digest)=32),
    retention_cutoff TEXT NOT NULL,
    block_ordinal INTEGER NOT NULL CHECK(block_ordinal>=0),
    first_sequence INTEGER NOT NULL CHECK(first_sequence>=0),
    block_id INTEGER NOT NULL,
    PRIMARY KEY(generation_id,conversation_ordinal,block_ordinal),
    FOREIGN KEY(generation_id,creator_account_id)
        REFERENCES projection_generations(generation_id,creator_account_id) ON DELETE CASCADE,
    FOREIGN KEY(block_id,creator_account_id,conversation_ref)
        REFERENCES analysis_blocks(block_id,creator_account_id,conversation_ref)
) STRICT, WITHOUT ROWID;

CREATE UNIQUE INDEX analysis_selection_by_conversation
 ON generation_analysis_blocks(generation_id,conversation_ref,block_ordinal);
CREATE INDEX analysis_selection_by_participant
 ON generation_analysis_blocks(generation_id,participant_ref,started_at,conversation_ref)
 WHERE block_ordinal=0;
CREATE INDEX analysis_selection_by_conversation_prefix
 ON generation_analysis_blocks(generation_id,conversation_prefix) WHERE block_ordinal=0;
CREATE INDEX analysis_selection_by_participant_prefix
 ON generation_analysis_blocks(generation_id,participant_prefix) WHERE block_ordinal=0;
CREATE UNIQUE INDEX analysis_selection_by_block ON generation_analysis_blocks(block_id,generation_id);

CREATE TABLE analysis_messages (
    block_id INTEGER NOT NULL REFERENCES analysis_blocks(block_id) ON DELETE CASCADE,
    slot INTEGER NOT NULL CHECK(slot BETWEEN 0 AND 255),
    message_ref BLOB NOT NULL CHECK(length(message_ref)=32),
    source_ordinal INTEGER NOT NULL CHECK(source_ordinal>=0),
    sent_at TEXT NOT NULL,
    direction INTEGER NOT NULL CHECK(direction IN (0,1)),
    character_count INTEGER NOT NULL CHECK(character_count>=0),
    sentiment_label INTEGER NOT NULL CHECK(sentiment_label BETWEEN 0 AND 2),
    sentiment_score BLOB NOT NULL CHECK(length(sentiment_score)=8),
    sentiment_confidence BLOB NOT NULL CHECK(length(sentiment_confidence)=8),
    sentiment_evidence_count INTEGER NOT NULL CHECK(sentiment_evidence_count>=0),
    engagement_state INTEGER NOT NULL CHECK(engagement_state BETWEEN 0 AND 7),
    engagement_confidence BLOB NOT NULL CHECK(length(engagement_confidence)=8),
    engagement_signal_count INTEGER NOT NULL CHECK(engagement_signal_count>=0),
    input_digest BLOB NOT NULL CHECK(length(input_digest)=32),
    PRIMARY KEY(block_id,slot)
) STRICT, WITHOUT ROWID;

CREATE INDEX analysis_messages_by_ref ON analysis_messages(message_ref,block_id);
CREATE INDEX analysis_messages_by_direction ON analysis_messages(block_id,direction,slot);

CREATE TABLE analysis_concepts (
    concept_id INTEGER PRIMARY KEY,
    owner_generation TEXT NOT NULL,
    creator_account_id TEXT NOT NULL,
    kind INTEGER NOT NULL CHECK(kind IN (0,1)),
    reference BLOB NOT NULL CHECK(length(reference)=32),
    node_prefix BLOB NOT NULL CHECK(length(node_prefix)=8),
    taxonomy_or_type TEXT NOT NULL,
    label TEXT,
    UNIQUE(creator_account_id,kind,reference),
    CHECK((kind=0 AND label IS NOT NULL) OR (kind=1 AND label IS NULL))
) STRICT;

CREATE INDEX analysis_concepts_by_prefix ON analysis_concepts(creator_account_id,node_prefix);

CREATE TABLE analysis_mentions (
    block_id INTEGER NOT NULL,
    slot INTEGER NOT NULL,
    kind INTEGER NOT NULL CHECK(kind IN (0,1)),
    occurrence INTEGER NOT NULL CHECK(occurrence>=0),
    concept_id INTEGER NOT NULL REFERENCES analysis_concepts(concept_id),
    confidence BLOB NOT NULL CHECK(length(confidence)=8),
    evidence_count INTEGER,
    PRIMARY KEY(block_id,slot,kind,occurrence),
    FOREIGN KEY(block_id,slot) REFERENCES analysis_messages(block_id,slot) ON DELETE CASCADE,
    CHECK((kind=0 AND evidence_count IS NOT NULL AND evidence_count>=0)
        OR (kind=1 AND evidence_count IS NULL))
) STRICT, WITHOUT ROWID;

CREATE INDEX analysis_mentions_by_concept ON analysis_mentions(concept_id,block_id,slot);

CREATE TABLE analysis_lookup (
    block_id INTEGER NOT NULL,
    slot INTEGER NOT NULL,
    family INTEGER NOT NULL CHECK(family IN (0,1)),
    selector INTEGER NOT NULL CHECK(selector>=0),
    prefix BLOB NOT NULL CHECK(length(prefix)=8),
    PRIMARY KEY(block_id,slot,family,selector),
    FOREIGN KEY(block_id,slot) REFERENCES analysis_messages(block_id,slot) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

CREATE INDEX analysis_lookup_by_prefix ON analysis_lookup(family,prefix,block_id);

CREATE TRIGGER analysis_layout_immutable BEFORE UPDATE OF graph_layout ON projection_generations
WHEN NEW.graph_layout<>OLD.graph_layout
BEGIN SELECT RAISE(ABORT,'analysis_layout_immutable'); END;

CREATE TRIGGER analysis_layout_insert BEFORE INSERT ON projection_generations
WHEN (NEW.graph_layout='analysis' AND NEW.status<>'building')
 OR EXISTS(SELECT 1 FROM projection_generations
    WHERE (graph_layout='analysis' OR NEW.graph_layout='analysis')
      AND (generation_id=NEW.generation_id OR
          (NEW.status='active' AND status='active' AND creator_account_id=NEW.creator_account_id)))
BEGIN SELECT RAISE(ABORT,'analysis_layout_invalid'); END;

CREATE TRIGGER analysis_generation_binding_immutable BEFORE UPDATE OF generation_id,creator_account_id,
    canonical_revision,canonical_content_digest,pipeline_revision,pipeline_config_digest,
    pipeline_identity_digest,publication_epoch ON projection_generations
WHEN OLD.graph_layout='analysis'
BEGIN SELECT RAISE(ABORT,'analysis_generation_binding_immutable'); END;

CREATE TRIGGER analysis_selection_digest_seal BEFORE UPDATE OF analysis_selection_digest ON projection_generations
WHEN OLD.status<>'building' OR OLD.analysis_selection_digest IS NOT NULL
BEGIN SELECT RAISE(ABORT,'analysis_selection_digest_sealed'); END;

CREATE TRIGGER analysis_layout_graph_owned_nodes BEFORE INSERT ON graph_owned_nodes
WHEN EXISTS(SELECT 1 FROM projection_generations
    WHERE generation_id=NEW.generation_id AND graph_layout='analysis')
BEGIN SELECT RAISE(ABORT,'analysis_layout_invalid'); END;

CREATE TRIGGER analysis_layout_graph_owned_edges BEFORE INSERT ON graph_owned_edges
WHEN EXISTS(SELECT 1 FROM projection_generations
    WHERE generation_id=NEW.generation_id AND graph_layout='analysis')
BEGIN SELECT RAISE(ABORT,'analysis_layout_invalid'); END;

CREATE TRIGGER analysis_layout_generation_graph_segments BEFORE INSERT ON generation_graph_segments
WHEN EXISTS(SELECT 1 FROM projection_generations
    WHERE generation_id=NEW.generation_id AND graph_layout='analysis')
BEGIN SELECT RAISE(ABORT,'analysis_layout_invalid'); END;

CREATE TRIGGER analysis_blocks_insert_guard BEFORE INSERT ON analysis_blocks
WHEN NOT (EXISTS(SELECT 1 FROM projection_generations AS g
    JOIN projection_publication_epochs AS e USING(publication_epoch)
    WHERE g.generation_id=NEW.owner_generation AND g.creator_account_id=NEW.creator_account_id
      AND g.graph_layout='analysis' AND g.status='building' AND e.state='open')
    AND NOT EXISTS(SELECT 1 FROM analysis_blocks WHERE block_id=NEW.block_id
        OR (creator_account_id=NEW.creator_account_id AND digest=NEW.digest)))
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;

CREATE TRIGGER analysis_blocks_immutable BEFORE UPDATE ON analysis_blocks
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;

CREATE TRIGGER analysis_blocks_delete_guard BEFORE DELETE ON analysis_blocks
WHEN EXISTS(SELECT 1 FROM generation_analysis_blocks WHERE block_id=OLD.block_id)
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;

CREATE TRIGGER generation_content_analysis_blocks_insert AFTER INSERT ON analysis_blocks
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;

CREATE TRIGGER generation_content_analysis_blocks_delete AFTER DELETE ON analysis_blocks
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;

CREATE TRIGGER generation_analysis_blocks_insert_guard BEFORE INSERT ON generation_analysis_blocks
WHEN NOT (EXISTS(SELECT 1 FROM projection_generations AS g
    JOIN projection_publication_epochs AS e USING(publication_epoch)
    WHERE g.generation_id=NEW.generation_id AND g.creator_account_id=NEW.creator_account_id
      AND g.graph_layout='analysis' AND g.status='building' AND e.state='open')
    AND EXISTS(SELECT 1 FROM analysis_blocks AS b WHERE b.block_id=NEW.block_id
        AND b.creator_account_id=NEW.creator_account_id AND b.conversation_ref=NEW.conversation_ref)
    AND NOT EXISTS(SELECT 1 FROM generation_analysis_blocks AS s WHERE s.generation_id=NEW.generation_id
        AND (s.block_id=NEW.block_id OR (s.block_ordinal=NEW.block_ordinal AND
             (s.conversation_ref=NEW.conversation_ref OR s.conversation_ordinal=NEW.conversation_ordinal)))))
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;

CREATE TRIGGER generation_analysis_blocks_immutable BEFORE UPDATE ON generation_analysis_blocks
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;

CREATE TRIGGER generation_analysis_blocks_delete_guard BEFORE DELETE ON generation_analysis_blocks
WHEN EXISTS(SELECT 1 FROM projection_generations WHERE generation_id=OLD.generation_id
    AND status NOT IN ('building','retired'))
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;

CREATE TRIGGER generation_content_generation_analysis_blocks_insert AFTER INSERT ON generation_analysis_blocks
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;

CREATE TRIGGER generation_content_generation_analysis_blocks_delete AFTER DELETE ON generation_analysis_blocks
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;

CREATE TRIGGER analysis_messages_insert_guard BEFORE INSERT ON analysis_messages
WHEN NOT (EXISTS(SELECT 1 FROM analysis_blocks AS b
    WHERE b.block_id=NEW.block_id AND EXISTS(SELECT 1 FROM projection_generations AS g
    JOIN projection_publication_epochs AS e USING(publication_epoch)
    WHERE g.generation_id=b.owner_generation AND g.creator_account_id=b.creator_account_id
      AND g.graph_layout='analysis' AND g.status='building' AND e.state='open')
      AND NOT EXISTS(SELECT 1 FROM generation_analysis_blocks AS s
          WHERE s.block_id=b.block_id AND s.generation_id<>b.owner_generation))
    AND NOT EXISTS(SELECT 1 FROM analysis_messages WHERE block_id=NEW.block_id AND slot=NEW.slot))
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;

CREATE TRIGGER analysis_messages_immutable BEFORE UPDATE ON analysis_messages
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;

CREATE TRIGGER analysis_messages_delete_guard BEFORE DELETE ON analysis_messages
WHEN EXISTS(SELECT 1 FROM generation_analysis_blocks WHERE block_id=OLD.block_id)
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;

CREATE TRIGGER generation_content_analysis_messages_insert AFTER INSERT ON analysis_messages
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;

CREATE TRIGGER generation_content_analysis_messages_delete AFTER DELETE ON analysis_messages
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;

CREATE TRIGGER analysis_concepts_insert_guard BEFORE INSERT ON analysis_concepts
WHEN NOT (EXISTS(SELECT 1 FROM projection_generations AS g
    JOIN projection_publication_epochs AS e USING(publication_epoch)
    WHERE g.generation_id=NEW.owner_generation AND g.creator_account_id=NEW.creator_account_id
      AND g.graph_layout='analysis' AND g.status='building' AND e.state='open')
    AND NOT EXISTS(SELECT 1 FROM analysis_concepts WHERE concept_id=NEW.concept_id OR
        (creator_account_id=NEW.creator_account_id AND kind=NEW.kind AND reference=NEW.reference)))
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;

CREATE TRIGGER analysis_concepts_immutable BEFORE UPDATE ON analysis_concepts
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;

CREATE TRIGGER analysis_concepts_delete_guard BEFORE DELETE ON analysis_concepts
WHEN EXISTS(SELECT 1 FROM analysis_mentions WHERE concept_id=OLD.concept_id)
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;

CREATE TRIGGER generation_content_analysis_concepts_insert AFTER INSERT ON analysis_concepts
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;

CREATE TRIGGER generation_content_analysis_concepts_delete AFTER DELETE ON analysis_concepts
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;

CREATE TRIGGER analysis_mentions_insert_guard BEFORE INSERT ON analysis_mentions
WHEN NOT (EXISTS(SELECT 1 FROM analysis_blocks AS b
    WHERE b.block_id=NEW.block_id AND EXISTS(SELECT 1 FROM projection_generations AS g
    JOIN projection_publication_epochs AS e USING(publication_epoch)
    WHERE g.generation_id=b.owner_generation AND g.creator_account_id=b.creator_account_id
      AND g.graph_layout='analysis' AND g.status='building' AND e.state='open')
      AND NOT EXISTS(SELECT 1 FROM generation_analysis_blocks AS s
          WHERE s.block_id=b.block_id AND s.generation_id<>b.owner_generation))
    AND EXISTS(SELECT 1 FROM analysis_messages AS m JOIN analysis_blocks AS b USING(block_id)
        JOIN analysis_concepts AS c USING(creator_account_id)
        WHERE m.block_id=NEW.block_id AND m.slot=NEW.slot AND c.concept_id=NEW.concept_id AND c.kind=NEW.kind)
    AND NOT EXISTS(SELECT 1 FROM analysis_mentions WHERE block_id=NEW.block_id AND slot=NEW.slot
        AND kind=NEW.kind AND occurrence=NEW.occurrence))
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;

CREATE TRIGGER analysis_mentions_immutable BEFORE UPDATE ON analysis_mentions
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;

CREATE TRIGGER analysis_mentions_delete_guard BEFORE DELETE ON analysis_mentions
WHEN EXISTS(SELECT 1 FROM generation_analysis_blocks WHERE block_id=OLD.block_id)
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;

CREATE TRIGGER generation_content_analysis_mentions_insert AFTER INSERT ON analysis_mentions
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;

CREATE TRIGGER generation_content_analysis_mentions_delete AFTER DELETE ON analysis_mentions
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;

CREATE TRIGGER analysis_lookup_insert_guard BEFORE INSERT ON analysis_lookup
WHEN NOT (EXISTS(SELECT 1 FROM analysis_blocks AS b
    WHERE b.block_id=NEW.block_id AND EXISTS(SELECT 1 FROM projection_generations AS g
    JOIN projection_publication_epochs AS e USING(publication_epoch)
    WHERE g.generation_id=b.owner_generation AND g.creator_account_id=b.creator_account_id
      AND g.graph_layout='analysis' AND g.status='building' AND e.state='open')
      AND NOT EXISTS(SELECT 1 FROM generation_analysis_blocks AS s
          WHERE s.block_id=b.block_id AND s.generation_id<>b.owner_generation))
    AND EXISTS(SELECT 1 FROM analysis_messages WHERE block_id=NEW.block_id AND slot=NEW.slot)
    AND NOT EXISTS(SELECT 1 FROM analysis_lookup WHERE block_id=NEW.block_id AND slot=NEW.slot
        AND family=NEW.family AND selector=NEW.selector))
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;

CREATE TRIGGER analysis_lookup_immutable BEFORE UPDATE ON analysis_lookup
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;

CREATE TRIGGER analysis_lookup_delete_guard BEFORE DELETE ON analysis_lookup
WHEN EXISTS(SELECT 1 FROM generation_analysis_blocks WHERE block_id=OLD.block_id)
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;

CREATE TRIGGER generation_content_analysis_lookup_insert AFTER INSERT ON analysis_lookup
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;

CREATE TRIGGER generation_content_analysis_lookup_delete AFTER DELETE ON analysis_lookup
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;

CREATE TRIGGER analysis_selection_reclaim AFTER DELETE ON generation_analysis_blocks
WHEN NOT EXISTS(SELECT 1 FROM generation_analysis_blocks WHERE block_id=OLD.block_id)
BEGIN
    DELETE FROM analysis_blocks WHERE block_id=OLD.block_id;
END;

CREATE TRIGGER analysis_block_reclaim AFTER DELETE ON analysis_blocks
BEGIN DELETE FROM analysis_messages WHERE block_id=OLD.block_id; END;

CREATE TRIGGER analysis_message_reclaim AFTER DELETE ON analysis_messages
BEGIN
    DELETE FROM analysis_lookup WHERE block_id=OLD.block_id AND slot=OLD.slot;
    DELETE FROM analysis_mentions WHERE block_id=OLD.block_id AND slot=OLD.slot;
END;

CREATE TRIGGER analysis_concept_reclaim AFTER DELETE ON analysis_mentions
WHEN NOT EXISTS(SELECT 1 FROM analysis_mentions WHERE concept_id=OLD.concept_id)
BEGIN DELETE FROM analysis_concepts WHERE concept_id=OLD.concept_id; END;

CREATE TRIGGER analysis_generation_reclaim AFTER DELETE ON projection_generations
WHEN OLD.graph_layout='analysis'
BEGIN
    DELETE FROM generation_analysis_blocks WHERE generation_id=OLD.generation_id;
    DELETE FROM analysis_blocks WHERE owner_generation=OLD.generation_id
        AND block_id NOT IN (SELECT block_id FROM generation_analysis_blocks);
    DELETE FROM analysis_concepts WHERE owner_generation=OLD.generation_id
        AND concept_id NOT IN (SELECT concept_id FROM analysis_mentions);
END;
