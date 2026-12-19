-- Old publications lack winning source versions. Rebuild them from canonical history.
DROP TRIGGER analysis_generation_reclaim;
DROP TRIGGER analysis_selection_reclaim;
DROP TRIGGER analysis_message_reclaim;
DROP TRIGGER analysis_block_reclaim;
DROP TRIGGER analysis_concept_reclaim;
DROP TRIGGER analysis_concepts_delete_guard;
DROP TRIGGER analysis_mentions_delete_guard;
DROP TRIGGER analysis_lookup_delete_guard;
DROP TRIGGER analysis_messages_delete_guard;
DROP TRIGGER generation_analysis_blocks_delete_guard;
DROP TRIGGER analysis_blocks_delete_guard;
UPDATE projection_generations SET status='retired',retired_at=coalesce(activated_at,validated_at,started_at)
 WHERE graph_layout='analysis' AND status<>'retired';
DELETE FROM projection_generations WHERE graph_layout='analysis';
DROP TABLE analysis_lookup;
DROP TABLE analysis_mentions;
DROP TABLE analysis_messages;
DROP TABLE generation_analysis_blocks;
DROP TABLE analysis_blocks;
DELETE FROM analysis_concepts;

CREATE TABLE analysis_publications (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    generation_id TEXT NOT NULL UNIQUE,
    creator_account_id TEXT NOT NULL,
    basis INTEGER NOT NULL CHECK(basis>=0),
    retention_cutoff TEXT NOT NULL,
    published INTEGER NOT NULL DEFAULT 0 CHECK(published IN (0,1)),
    FOREIGN KEY(generation_id,creator_account_id) REFERENCES projection_generations(generation_id,creator_account_id) ON DELETE CASCADE
) STRICT;
CREATE INDEX analysis_pins ON analysis_publications(creator_account_id,basis);
CREATE TABLE analysis_closures (
    seq INTEGER NOT NULL REFERENCES analysis_publications(seq) ON DELETE CASCADE,
    family TEXT NOT NULL CHECK(family IN ('messages','metrics','relationships','ranks')),
    row_id INTEGER NOT NULL,
    PRIMARY KEY(seq,family,row_id)
) STRICT, WITHOUT ROWID;

-- An empty interval is private to the building generation. Only activation opens it.
CREATE TABLE analysis_messages (
    row_id INTEGER PRIMARY KEY,
    creator_account_id TEXT NOT NULL,
    valid_from INTEGER NOT NULL,valid_to INTEGER CHECK(valid_to>=valid_from),
    conversation_ref BLOB NOT NULL,message_ref BLOB NOT NULL CHECK(length(message_ref)=32),
    sent_at TEXT NOT NULL,stream_epoch INTEGER NOT NULL,source_seq INTEGER NOT NULL,message_id TEXT NOT NULL,
    -- Source order can run backwards across fractional UTC timestamps.
    skipped INTEGER NOT NULL,direction INTEGER NOT NULL CHECK(direction IN(0,1)),
    character_count INTEGER NOT NULL CHECK(character_count>=0),sentiment_label INTEGER NOT NULL CHECK(sentiment_label BETWEEN 0 AND 2),
    sentiment_score BLOB NOT NULL CHECK(length(sentiment_score)=8),sentiment_confidence BLOB NOT NULL CHECK(length(sentiment_confidence)=8),
    sentiment_evidence_count INTEGER NOT NULL CHECK(sentiment_evidence_count>=0),
    engagement_state INTEGER NOT NULL CHECK(engagement_state BETWEEN 0 AND 7),
    engagement_confidence BLOB NOT NULL CHECK(length(engagement_confidence)=8),engagement_signal_count INTEGER NOT NULL CHECK(engagement_signal_count>=0),
    input_digest BLOB NOT NULL CHECK(length(input_digest)=32),question TEXT CHECK(question IS NULL OR json_valid(question)),
    CHECK(length(conversation_ref)=32)
) STRICT;
CREATE UNIQUE INDEX analysis_messages_live ON analysis_messages(creator_account_id,conversation_ref,sent_at,message_id) WHERE valid_to IS NULL;
CREATE INDEX analysis_messages_start ON analysis_messages(valid_from,valid_to);
CREATE INDEX analysis_messages_end ON analysis_messages(creator_account_id,valid_to) WHERE valid_to IS NOT NULL;
CREATE VIEW selected_analysis_messages AS
 SELECT p.generation_id,m.* FROM analysis_publications p JOIN analysis_messages m USING(creator_account_id)
 WHERE (m.valid_from=p.seq AND m.valid_to=p.seq AND p.published=0)
 OR (m.valid_from<=p.basis AND (m.valid_to IS NULL OR p.basis<m.valid_to)
   AND (p.published OR NOT EXISTS(SELECT 1 FROM analysis_closures x
         WHERE x.seq=p.seq AND x.family='messages' AND x.row_id=m.row_id)));

CREATE TRIGGER analysis_messages_insert_guard BEFORE INSERT ON analysis_messages
WHEN NEW.valid_to IS NOT NEW.valid_from OR EXISTS(SELECT 1 FROM analysis_messages WHERE row_id=NEW.row_id)
 OR NOT EXISTS(SELECT 1 FROM analysis_publications p JOIN projection_generations g USING(generation_id,creator_account_id)
    JOIN projection_publication_epochs e USING(publication_epoch)
    WHERE p.seq=NEW.valid_from AND p.creator_account_id=NEW.creator_account_id AND p.published=0
      AND g.status='building' AND e.state='open')
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;
CREATE TRIGGER analysis_messages_immutable BEFORE UPDATE OF
    row_id,creator_account_id,valid_from,conversation_ref,message_ref,sent_at,stream_epoch,source_seq,message_id,skipped,direction,character_count,sentiment_label,sentiment_score,sentiment_confidence,sentiment_evidence_count,engagement_state,engagement_confidence,engagement_signal_count,input_digest,question ON analysis_messages
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
CREATE TRIGGER analysis_messages_interval BEFORE UPDATE OF valid_to ON analysis_messages
WHEN NOT EXISTS(SELECT 1 FROM analysis_publications p JOIN projection_generations g USING(generation_id,creator_account_id)
 WHERE p.creator_account_id=OLD.creator_account_id AND g.status='active' AND p.published=0 AND
 ((OLD.valid_from=p.seq AND OLD.valid_to=p.seq AND NEW.valid_to IS NULL)
 OR (OLD.valid_to IS NULL AND NEW.valid_to=p.seq AND EXISTS(SELECT 1 FROM analysis_closures
 WHERE seq=p.seq AND family='messages' AND row_id=OLD.row_id))))
BEGIN SELECT RAISE(ABORT,'analysis_interval_invalid'); END;
CREATE TRIGGER analysis_messages_delete_guard BEFORE DELETE ON analysis_messages
WHEN EXISTS(SELECT 1 FROM analysis_publications p WHERE p.creator_account_id=OLD.creator_account_id
 AND ((p.basis>=OLD.valid_from AND (OLD.valid_to IS NULL OR p.basis<OLD.valid_to))
 OR (p.seq=OLD.valid_from AND OLD.valid_from=OLD.valid_to)))
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;

CREATE TABLE analysis_metrics (
    row_id INTEGER PRIMARY KEY,
    creator_account_id TEXT NOT NULL,
    valid_from INTEGER NOT NULL,valid_to INTEGER CHECK(valid_to>=valid_from),
    conversation_ref BLOB NOT NULL,participant_ref BLOB NOT NULL CHECK(length(participant_ref)=32),
    conversation_prefix BLOB NOT NULL CHECK(length(conversation_prefix)=8),participant_prefix BLOB NOT NULL CHECK(length(participant_prefix)=8),
    started_at TEXT NOT NULL,chat_key TEXT NOT NULL,input_digest BLOB NOT NULL CHECK(length(input_digest)=32),
    metrics TEXT NOT NULL CHECK(json_valid(metrics)),coverage TEXT CHECK(coverage IS NULL OR json_valid(coverage)),
    response_ticks TEXT NOT NULL,
    CHECK(length(conversation_ref)=32)
) STRICT;
CREATE UNIQUE INDEX analysis_metrics_live ON analysis_metrics(creator_account_id,conversation_ref) WHERE valid_to IS NULL;
CREATE INDEX analysis_metrics_start ON analysis_metrics(valid_from,valid_to);
CREATE INDEX analysis_metrics_end ON analysis_metrics(creator_account_id,valid_to) WHERE valid_to IS NOT NULL;
CREATE VIEW selected_analysis_metrics AS
 SELECT p.generation_id,m.* FROM analysis_publications p JOIN analysis_metrics m USING(creator_account_id)
 WHERE (m.valid_from=p.seq AND m.valid_to=p.seq AND p.published=0)
 OR (m.valid_from<=p.basis AND (m.valid_to IS NULL OR p.basis<m.valid_to)
   AND (p.published OR NOT EXISTS(SELECT 1 FROM analysis_closures x
         WHERE x.seq=p.seq AND x.family='metrics' AND x.row_id=m.row_id)));

CREATE TRIGGER analysis_metrics_insert_guard BEFORE INSERT ON analysis_metrics
WHEN NEW.valid_to IS NOT NEW.valid_from OR EXISTS(SELECT 1 FROM analysis_metrics WHERE row_id=NEW.row_id)
 OR NOT EXISTS(SELECT 1 FROM analysis_publications p JOIN projection_generations g USING(generation_id,creator_account_id)
    JOIN projection_publication_epochs e USING(publication_epoch)
    WHERE p.seq=NEW.valid_from AND p.creator_account_id=NEW.creator_account_id AND p.published=0
      AND g.status='building' AND e.state='open')
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;
CREATE TRIGGER analysis_metrics_immutable BEFORE UPDATE OF
    row_id,creator_account_id,valid_from,conversation_ref,participant_ref,conversation_prefix,participant_prefix,started_at,chat_key,input_digest,metrics,coverage,response_ticks ON analysis_metrics
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
CREATE TRIGGER analysis_metrics_interval BEFORE UPDATE OF valid_to ON analysis_metrics
WHEN NOT EXISTS(SELECT 1 FROM analysis_publications p JOIN projection_generations g USING(generation_id,creator_account_id)
 WHERE p.creator_account_id=OLD.creator_account_id AND g.status='active' AND p.published=0 AND
 ((OLD.valid_from=p.seq AND OLD.valid_to=p.seq AND NEW.valid_to IS NULL)
 OR (OLD.valid_to IS NULL AND NEW.valid_to=p.seq AND EXISTS(SELECT 1 FROM analysis_closures
 WHERE seq=p.seq AND family='metrics' AND row_id=OLD.row_id))))
BEGIN SELECT RAISE(ABORT,'analysis_interval_invalid'); END;
CREATE TRIGGER analysis_metrics_delete_guard BEFORE DELETE ON analysis_metrics
WHEN EXISTS(SELECT 1 FROM analysis_publications p WHERE p.creator_account_id=OLD.creator_account_id
 AND ((p.basis>=OLD.valid_from AND (OLD.valid_to IS NULL OR p.basis<OLD.valid_to))
 OR (p.seq=OLD.valid_from AND OLD.valid_from=OLD.valid_to)))
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;

CREATE TABLE analysis_relationships (
    row_id INTEGER PRIMARY KEY,
    creator_account_id TEXT NOT NULL,
    valid_from INTEGER NOT NULL,valid_to INTEGER CHECK(valid_to>=valid_from),
    conversation_ref BLOB NOT NULL,kind INTEGER NOT NULL CHECK(kind IN (0,1)),
    target BLOB NOT NULL CHECK(length(target)=32),predecessor BLOB NOT NULL CHECK(length(predecessor)=32),
    elapsed INTEGER NOT NULL CHECK(elapsed>=0),response INTEGER NOT NULL CHECK(response IN(0,1)),
    prefix BLOB NOT NULL CHECK(length(prefix)=8),
    CHECK(length(conversation_ref)=32)
) STRICT;
CREATE UNIQUE INDEX analysis_relationships_live ON analysis_relationships(creator_account_id,kind,target) WHERE valid_to IS NULL;
CREATE INDEX analysis_relationships_start ON analysis_relationships(valid_from,valid_to);
CREATE INDEX analysis_relationships_end ON analysis_relationships(creator_account_id,valid_to) WHERE valid_to IS NOT NULL;
CREATE VIEW selected_analysis_relationships AS
 SELECT p.generation_id,m.* FROM analysis_publications p JOIN analysis_relationships m USING(creator_account_id)
 WHERE (m.valid_from=p.seq AND m.valid_to=p.seq AND p.published=0)
 OR (m.valid_from<=p.basis AND (m.valid_to IS NULL OR p.basis<m.valid_to)
   AND (p.published OR NOT EXISTS(SELECT 1 FROM analysis_closures x
         WHERE x.seq=p.seq AND x.family='relationships' AND x.row_id=m.row_id)));

CREATE TRIGGER analysis_relationships_insert_guard BEFORE INSERT ON analysis_relationships
WHEN NEW.valid_to IS NOT NEW.valid_from OR EXISTS(SELECT 1 FROM analysis_relationships WHERE row_id=NEW.row_id)
 OR NOT EXISTS(SELECT 1 FROM analysis_publications p JOIN projection_generations g USING(generation_id,creator_account_id)
    JOIN projection_publication_epochs e USING(publication_epoch)
    WHERE p.seq=NEW.valid_from AND p.creator_account_id=NEW.creator_account_id AND p.published=0
      AND g.status='building' AND e.state='open')
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;
CREATE TRIGGER analysis_relationships_immutable BEFORE UPDATE OF
    row_id,creator_account_id,valid_from,conversation_ref,kind,target,predecessor,elapsed,response,prefix ON analysis_relationships
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
CREATE TRIGGER analysis_relationships_interval BEFORE UPDATE OF valid_to ON analysis_relationships
WHEN NOT EXISTS(SELECT 1 FROM analysis_publications p JOIN projection_generations g USING(generation_id,creator_account_id)
 WHERE p.creator_account_id=OLD.creator_account_id AND g.status='active' AND p.published=0 AND
 ((OLD.valid_from=p.seq AND OLD.valid_to=p.seq AND NEW.valid_to IS NULL)
 OR (OLD.valid_to IS NULL AND NEW.valid_to=p.seq AND EXISTS(SELECT 1 FROM analysis_closures
 WHERE seq=p.seq AND family='relationships' AND row_id=OLD.row_id))))
BEGIN SELECT RAISE(ABORT,'analysis_interval_invalid'); END;
CREATE TRIGGER analysis_relationships_delete_guard BEFORE DELETE ON analysis_relationships
WHEN EXISTS(SELECT 1 FROM analysis_publications p WHERE p.creator_account_id=OLD.creator_account_id
 AND ((p.basis>=OLD.valid_from AND (OLD.valid_to IS NULL OR p.basis<OLD.valid_to))
 OR (p.seq=OLD.valid_from AND OLD.valid_from=OLD.valid_to)))
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;

CREATE TABLE analysis_ranks (
    row_id INTEGER PRIMARY KEY,
    creator_account_id TEXT NOT NULL,
    valid_from INTEGER NOT NULL,valid_to INTEGER CHECK(valid_to>=valid_from),
    conversation_ref BLOB NOT NULL,level INTEGER NOT NULL CHECK(level BETWEEN 0 AND 10),
    bucket INTEGER NOT NULL CHECK(bucket>=0),samples INTEGER NOT NULL CHECK(samples>0),
    CHECK(length(conversation_ref)=32)
) STRICT;
CREATE UNIQUE INDEX analysis_ranks_live ON analysis_ranks(creator_account_id,conversation_ref,level,bucket) WHERE valid_to IS NULL;
CREATE INDEX analysis_ranks_start ON analysis_ranks(valid_from,valid_to);
CREATE INDEX analysis_ranks_end ON analysis_ranks(creator_account_id,valid_to) WHERE valid_to IS NOT NULL;
CREATE VIEW selected_analysis_ranks AS
 SELECT p.generation_id,m.* FROM analysis_publications p JOIN analysis_ranks m USING(creator_account_id)
 WHERE (m.valid_from=p.seq AND m.valid_to=p.seq AND p.published=0)
 OR (m.valid_from<=p.basis AND (m.valid_to IS NULL OR p.basis<m.valid_to)
   AND (p.published OR NOT EXISTS(SELECT 1 FROM analysis_closures x
         WHERE x.seq=p.seq AND x.family='ranks' AND x.row_id=m.row_id)));

CREATE TRIGGER analysis_ranks_insert_guard BEFORE INSERT ON analysis_ranks
WHEN NEW.valid_to IS NOT NEW.valid_from OR EXISTS(SELECT 1 FROM analysis_ranks WHERE row_id=NEW.row_id)
 OR NOT EXISTS(SELECT 1 FROM analysis_publications p JOIN projection_generations g USING(generation_id,creator_account_id)
    JOIN projection_publication_epochs e USING(publication_epoch)
    WHERE p.seq=NEW.valid_from AND p.creator_account_id=NEW.creator_account_id AND p.published=0
      AND g.status='building' AND e.state='open')
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;
CREATE TRIGGER analysis_ranks_immutable BEFORE UPDATE OF
    row_id,creator_account_id,valid_from,conversation_ref,level,bucket,samples ON analysis_ranks
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
CREATE TRIGGER analysis_ranks_interval BEFORE UPDATE OF valid_to ON analysis_ranks
WHEN NOT EXISTS(SELECT 1 FROM analysis_publications p JOIN projection_generations g USING(generation_id,creator_account_id)
 WHERE p.creator_account_id=OLD.creator_account_id AND g.status='active' AND p.published=0 AND
 ((OLD.valid_from=p.seq AND OLD.valid_to=p.seq AND NEW.valid_to IS NULL)
 OR (OLD.valid_to IS NULL AND NEW.valid_to=p.seq AND EXISTS(SELECT 1 FROM analysis_closures
 WHERE seq=p.seq AND family='ranks' AND row_id=OLD.row_id))))
BEGIN SELECT RAISE(ABORT,'analysis_interval_invalid'); END;
CREATE TRIGGER analysis_ranks_delete_guard BEFORE DELETE ON analysis_ranks
WHEN EXISTS(SELECT 1 FROM analysis_publications p WHERE p.creator_account_id=OLD.creator_account_id
 AND ((p.basis>=OLD.valid_from AND (OLD.valid_to IS NULL OR p.basis<OLD.valid_to))
 OR (p.seq=OLD.valid_from AND OLD.valid_from=OLD.valid_to)))
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;

CREATE INDEX analysis_messages_by_ref ON analysis_messages(creator_account_id,message_ref);
CREATE INDEX analysis_messages_by_time ON analysis_messages(creator_account_id,sent_at,message_id) WHERE valid_to IS NULL;
CREATE INDEX analysis_messages_order ON analysis_messages(creator_account_id,conversation_ref,sent_at,stream_epoch,source_seq,message_id);
CREATE INDEX analysis_selection_by_participant ON analysis_metrics(creator_account_id,participant_ref,started_at,conversation_ref);
CREATE INDEX analysis_selection_by_conversation_prefix ON analysis_metrics(creator_account_id,conversation_prefix);
CREATE INDEX analysis_selection_by_participant_prefix ON analysis_metrics(creator_account_id,participant_prefix);
CREATE INDEX analysis_metrics_key ON analysis_metrics(creator_account_id,conversation_ref);
CREATE INDEX analysis_edges_by_prefix ON analysis_relationships(creator_account_id,prefix);
CREATE INDEX analysis_edges_by_chat ON analysis_relationships(creator_account_id,conversation_ref,kind,target);
CREATE INDEX analysis_extreme ON analysis_relationships(creator_account_id,conversation_ref,kind,elapsed) WHERE valid_to IS NULL;
CREATE INDEX analysis_ranks_key ON analysis_ranks(creator_account_id,conversation_ref,level,bucket);

CREATE TABLE analysis_mentions (
    fact_id INTEGER NOT NULL REFERENCES analysis_messages(row_id) ON DELETE CASCADE,
    kind INTEGER NOT NULL CHECK(kind IN (0,1)),occurrence INTEGER NOT NULL CHECK(occurrence>=0),
    concept_id INTEGER NOT NULL REFERENCES analysis_concepts(concept_id),
    confidence BLOB NOT NULL CHECK(length(confidence)=8),evidence_count INTEGER,
    PRIMARY KEY(fact_id,kind,occurrence),
    CHECK((kind=0 AND evidence_count IS NOT NULL AND evidence_count>=0) OR (kind=1 AND evidence_count IS NULL))
) STRICT, WITHOUT ROWID;
CREATE INDEX analysis_mentions_by_concept ON analysis_mentions(concept_id,fact_id);
CREATE TABLE analysis_lookup (
    fact_id INTEGER NOT NULL REFERENCES analysis_messages(row_id) ON DELETE CASCADE,
    family INTEGER NOT NULL CHECK(family IN (0,1)),selector INTEGER NOT NULL CHECK(selector>=0),
    prefix BLOB NOT NULL CHECK(length(prefix)=8),
    PRIMARY KEY(fact_id,family,selector)
) STRICT, WITHOUT ROWID;
CREATE INDEX analysis_lookup_by_prefix ON analysis_lookup(family,prefix,fact_id);
CREATE TRIGGER analysis_concepts_delete_guard BEFORE DELETE ON analysis_concepts
WHEN EXISTS(SELECT 1 FROM analysis_mentions WHERE concept_id=OLD.concept_id)
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;
CREATE TRIGGER analysis_concept_reclaim AFTER DELETE ON analysis_mentions
WHEN NOT EXISTS(SELECT 1 FROM analysis_mentions WHERE concept_id=OLD.concept_id)
BEGIN DELETE FROM analysis_concepts WHERE concept_id=OLD.concept_id; END;

CREATE TRIGGER analysis_publications_insert_guard BEFORE INSERT ON analysis_publications
WHEN NEW.published OR EXISTS(SELECT 1 FROM analysis_publications WHERE seq=NEW.seq OR generation_id=NEW.generation_id)
 OR NOT EXISTS(SELECT 1 FROM projection_generations WHERE generation_id=NEW.generation_id
    AND creator_account_id=NEW.creator_account_id AND status='building' AND graph_layout='analysis')
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;
CREATE TRIGGER analysis_publications_seal BEFORE UPDATE ON analysis_publications
WHEN OLD.published OR NOT NEW.published OR NEW.basis<>OLD.seq OR NEW.seq<>OLD.seq
 OR NEW.generation_id<>OLD.generation_id OR NEW.creator_account_id<>OLD.creator_account_id
 OR NEW.retention_cutoff<>OLD.retention_cutoff
 OR NOT EXISTS(SELECT 1 FROM projection_generations WHERE generation_id=OLD.generation_id AND status='active')
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
CREATE TRIGGER analysis_publications_delete_guard BEFORE DELETE ON analysis_publications
WHEN EXISTS(SELECT 1 FROM projection_generations WHERE generation_id=OLD.generation_id)
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;
CREATE TRIGGER analysis_closures_insert_guard BEFORE INSERT ON analysis_closures
WHEN NOT EXISTS(SELECT 1 FROM analysis_publications JOIN projection_generations USING(generation_id)
 WHERE seq=NEW.seq AND status='building')
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;
CREATE TRIGGER analysis_closures_immutable BEFORE UPDATE ON analysis_closures
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
CREATE TRIGGER analysis_closures_delete_guard BEFORE DELETE ON analysis_closures
WHEN EXISTS(SELECT 1 FROM analysis_publications WHERE seq=OLD.seq AND published=0)
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;
CREATE TRIGGER analysis_mentions_insert_guard BEFORE INSERT ON analysis_mentions
WHEN NOT EXISTS(SELECT 1 FROM analysis_messages m JOIN analysis_publications p ON p.seq=m.valid_from
 JOIN projection_generations g USING(generation_id) WHERE m.row_id=NEW.fact_id AND m.valid_to=m.valid_from AND g.status='building')
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;
CREATE TRIGGER analysis_mentions_immutable BEFORE UPDATE ON analysis_mentions
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
CREATE TRIGGER analysis_mentions_delete_guard BEFORE DELETE ON analysis_mentions
WHEN EXISTS(SELECT 1 FROM analysis_messages WHERE row_id=OLD.fact_id)
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;
CREATE TRIGGER analysis_lookup_insert_guard BEFORE INSERT ON analysis_lookup
WHEN NOT EXISTS(SELECT 1 FROM analysis_messages m JOIN analysis_publications p ON p.seq=m.valid_from
 JOIN projection_generations g USING(generation_id) WHERE m.row_id=NEW.fact_id AND m.valid_to=m.valid_from AND g.status='building')
BEGIN SELECT RAISE(ABORT,'analysis_insert_invalid'); END;
CREATE TRIGGER analysis_lookup_immutable BEFORE UPDATE ON analysis_lookup
BEGIN SELECT RAISE(ABORT,'analysis_immutable'); END;
CREATE TRIGGER analysis_lookup_delete_guard BEFORE DELETE ON analysis_lookup
WHEN EXISTS(SELECT 1 FROM analysis_messages WHERE row_id=OLD.fact_id)
BEGIN SELECT RAISE(ABORT,'analysis_content_referenced'); END;
CREATE TRIGGER analysis_publish AFTER UPDATE OF status ON projection_generations
WHEN NEW.status='active' AND OLD.status='activation_pending' AND NEW.graph_layout='analysis'
BEGIN
    SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM analysis_publications p WHERE p.generation_id=NEW.generation_id
        AND p.published=0 AND p.basis=coalesce((SELECT seq FROM analysis_publications WHERE
        generation_id=NEW.expected_active_generation_id AND published=1),0))
      THEN RAISE(ABORT,'analysis_base_changed') END;
    UPDATE analysis_messages SET valid_to=(SELECT seq FROM analysis_publications WHERE generation_id=NEW.generation_id)
      WHERE row_id IN (SELECT row_id FROM analysis_closures WHERE family='messages'
        AND seq=(SELECT seq FROM analysis_publications WHERE generation_id=NEW.generation_id))
        AND +valid_to IS NULL;
    UPDATE analysis_messages SET valid_to=NULL
      WHERE valid_from=(SELECT seq FROM analysis_publications WHERE generation_id=NEW.generation_id)
        AND valid_to=valid_from;
    UPDATE analysis_metrics SET valid_to=(SELECT seq FROM analysis_publications WHERE generation_id=NEW.generation_id)
      WHERE row_id IN (SELECT row_id FROM analysis_closures WHERE family='metrics'
        AND seq=(SELECT seq FROM analysis_publications WHERE generation_id=NEW.generation_id))
        AND +valid_to IS NULL;
    UPDATE analysis_metrics SET valid_to=NULL
      WHERE valid_from=(SELECT seq FROM analysis_publications WHERE generation_id=NEW.generation_id)
        AND valid_to=valid_from;
    UPDATE analysis_relationships SET valid_to=(SELECT seq FROM analysis_publications WHERE generation_id=NEW.generation_id)
      WHERE row_id IN (SELECT row_id FROM analysis_closures WHERE family='relationships'
        AND seq=(SELECT seq FROM analysis_publications WHERE generation_id=NEW.generation_id))
        AND +valid_to IS NULL;
    UPDATE analysis_relationships SET valid_to=NULL
      WHERE valid_from=(SELECT seq FROM analysis_publications WHERE generation_id=NEW.generation_id)
        AND valid_to=valid_from;
    UPDATE analysis_ranks SET valid_to=(SELECT seq FROM analysis_publications WHERE generation_id=NEW.generation_id)
      WHERE row_id IN (SELECT row_id FROM analysis_closures WHERE family='ranks'
        AND seq=(SELECT seq FROM analysis_publications WHERE generation_id=NEW.generation_id))
        AND +valid_to IS NULL;
    UPDATE analysis_ranks SET valid_to=NULL
      WHERE valid_from=(SELECT seq FROM analysis_publications WHERE generation_id=NEW.generation_id)
        AND valid_to=valid_from;
    UPDATE analysis_publications SET published=1,basis=seq WHERE generation_id=NEW.generation_id;
    DELETE FROM analysis_closures WHERE seq=(SELECT seq FROM analysis_publications WHERE generation_id=NEW.generation_id);
END;

-- A departing basis releases only intervals it covered. Other bases can have gaps.
CREATE TRIGGER analysis_collect AFTER DELETE ON analysis_publications
BEGIN
    DELETE FROM analysis_messages WHERE valid_from=OLD.seq AND valid_to=OLD.seq;
    DELETE FROM analysis_messages WHERE creator_account_id=OLD.creator_account_id
      AND valid_from<=OLD.basis AND valid_to>OLD.basis
      AND NOT EXISTS (SELECT 1 FROM analysis_publications p
          WHERE p.creator_account_id=OLD.creator_account_id
            AND p.basis>=analysis_messages.valid_from AND p.basis<analysis_messages.valid_to);

    DELETE FROM analysis_metrics WHERE valid_from=OLD.seq AND valid_to=OLD.seq;
    DELETE FROM analysis_metrics WHERE creator_account_id=OLD.creator_account_id
      AND valid_from<=OLD.basis AND valid_to>OLD.basis
      AND NOT EXISTS (SELECT 1 FROM analysis_publications p
          WHERE p.creator_account_id=OLD.creator_account_id
            AND p.basis>=analysis_metrics.valid_from AND p.basis<analysis_metrics.valid_to);

    DELETE FROM analysis_relationships WHERE valid_from=OLD.seq AND valid_to=OLD.seq;
    DELETE FROM analysis_relationships WHERE creator_account_id=OLD.creator_account_id
      AND valid_from<=OLD.basis AND valid_to>OLD.basis
      AND NOT EXISTS (SELECT 1 FROM analysis_publications p
          WHERE p.creator_account_id=OLD.creator_account_id
            AND p.basis>=analysis_relationships.valid_from AND p.basis<analysis_relationships.valid_to);

    DELETE FROM analysis_ranks WHERE valid_from=OLD.seq AND valid_to=OLD.seq;
    DELETE FROM analysis_ranks WHERE creator_account_id=OLD.creator_account_id
      AND valid_from<=OLD.basis AND valid_to>OLD.basis
      AND NOT EXISTS (SELECT 1 FROM analysis_publications p
          WHERE p.creator_account_id=OLD.creator_account_id
            AND p.basis>=analysis_ranks.valid_from AND p.basis<analysis_ranks.valid_to);

END;
CREATE TRIGGER generation_content_analysis_publications_insert AFTER INSERT ON analysis_publications
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_publications_update AFTER UPDATE ON analysis_publications
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_publications_delete AFTER DELETE ON analysis_publications
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_closures_insert AFTER INSERT ON analysis_closures
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_closures_delete AFTER DELETE ON analysis_closures
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_messages_insert AFTER INSERT ON analysis_messages
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_messages_update AFTER UPDATE ON analysis_messages
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_messages_delete AFTER DELETE ON analysis_messages
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_metrics_insert AFTER INSERT ON analysis_metrics
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_metrics_update AFTER UPDATE ON analysis_metrics
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_metrics_delete AFTER DELETE ON analysis_metrics
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_relationships_insert AFTER INSERT ON analysis_relationships
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_relationships_update AFTER UPDATE ON analysis_relationships
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_relationships_delete AFTER DELETE ON analysis_relationships
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_ranks_insert AFTER INSERT ON analysis_ranks
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_ranks_update AFTER UPDATE ON analysis_ranks
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_ranks_delete AFTER DELETE ON analysis_ranks
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_mentions_insert AFTER INSERT ON analysis_mentions
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_mentions_delete AFTER DELETE ON analysis_mentions
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_lookup_insert AFTER INSERT ON analysis_lookup
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;
CREATE TRIGGER generation_content_analysis_lookup_delete AFTER DELETE ON analysis_lookup
BEGIN UPDATE generation_content_epoch SET value=value+1 WHERE singleton=1; END;

-- An empty replacement has no analysis publication to close the outgoing rows.
-- Use the start range for open intervals left behind by the newest basis.
CREATE TRIGGER analysis_empty AFTER DELETE ON analysis_publications
WHEN NOT EXISTS(SELECT 1 FROM analysis_publications
    WHERE creator_account_id=OLD.creator_account_id AND basis>=OLD.basis)
BEGIN
    DELETE FROM analysis_messages WHERE +creator_account_id=OLD.creator_account_id AND +valid_to IS NULL
      AND valid_from<=OLD.basis AND valid_from>coalesce((SELECT max(basis) FROM analysis_publications
          WHERE creator_account_id=OLD.creator_account_id),0);
    DELETE FROM analysis_metrics WHERE +creator_account_id=OLD.creator_account_id AND +valid_to IS NULL
      AND valid_from<=OLD.basis AND valid_from>coalesce((SELECT max(basis) FROM analysis_publications
          WHERE creator_account_id=OLD.creator_account_id),0);
    DELETE FROM analysis_relationships WHERE +creator_account_id=OLD.creator_account_id AND +valid_to IS NULL
      AND valid_from<=OLD.basis AND valid_from>coalesce((SELECT max(basis) FROM analysis_publications
          WHERE creator_account_id=OLD.creator_account_id),0);
    DELETE FROM analysis_ranks WHERE +creator_account_id=OLD.creator_account_id AND +valid_to IS NULL
      AND valid_from<=OLD.basis AND valid_from>coalesce((SELECT max(basis) FROM analysis_publications
          WHERE creator_account_id=OLD.creator_account_id),0);
END;
