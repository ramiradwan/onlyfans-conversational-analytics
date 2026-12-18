ALTER TABLE analytics_change_heads ADD COLUMN safety_identity BLOB NOT NULL
 DEFAULT X'00000000000000000000000000000000' CHECK(length(safety_identity)=16);
UPDATE analytics_change_heads SET safety_identity=randomblob(16);

DROP TRIGGER analytics_change_record;
CREATE TRIGGER analytics_change_record INSTEAD OF INSERT ON analytics_change_requests
BEGIN
 INSERT INTO analytics_change_heads(creator_account_id) SELECT NEW.creator_account_id
 WHERE NOT EXISTS(SELECT 1 FROM analytics_change_heads WHERE creator_account_id=NEW.creator_account_id);
 UPDATE analytics_change_heads SET change_revision=change_revision+1,
  safety_revision=safety_revision+(NEW.safety<>0),
  safety_identity=CASE WHEN NEW.safety<>0 THEN randomblob(16) ELSE safety_identity END,
  contribution_revision=contribution_revision+((NEW.change_flags&2)<>0)
  WHERE creator_account_id=NEW.creator_account_id;
 UPDATE analytics_dirty_scopes SET
  last_change_revision=(SELECT change_revision FROM analytics_change_heads WHERE creator_account_id=NEW.creator_account_id),
  change_flags=change_flags|NEW.change_flags|(CASE WHEN NEW.safety<>0 THEN 8 ELSE 0 END)
  WHERE creator_account_id=NEW.creator_account_id AND consumer='findings'
   AND (scope_kind,scope_key) IN (SELECT
    CASE WHEN a.scope_key IS NULL THEN NEW.scope_kind ELSE 'account' END,
    CASE WHEN a.scope_key IS NULL THEN NEW.scope_key ELSE '*' END
    FROM (SELECT 1) LEFT JOIN analytics_dirty_scopes AS a
      ON a.creator_account_id=NEW.creator_account_id AND a.consumer='findings'
      AND a.scope_kind='account' AND a.scope_key='*');
 INSERT INTO analytics_dirty_scopes
  SELECT NEW.creator_account_id,'findings',NEW.scope_kind,NEW.scope_key,change_revision,
   NEW.change_flags|(CASE WHEN NEW.safety<>0 THEN 8 ELSE 0 END)
  FROM analytics_change_heads WHERE creator_account_id=NEW.creator_account_id AND changes()=0;
END;

UPDATE analytics_change_limits SET tracking_sha256='3074dbd98fec7f119bdb88b9dce6c9e0b1a33ac23bd1edee5f1aa5f8ade868a2'
 WHERE singleton=1;
