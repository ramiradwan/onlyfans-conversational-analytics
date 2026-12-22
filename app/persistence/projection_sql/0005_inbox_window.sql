CREATE TABLE inbox_build (
    account TEXT NOT NULL, slot INTEGER NOT NULL, through TEXT NOT NULL,
    PRIMARY KEY (account,slot),
    FOREIGN KEY (account,slot) REFERENCES projection_accounts ON DELETE CASCADE
);
INSERT INTO inbox_build SELECT creator_account_id,projection_slot,'' FROM projection_accounts;

CREATE TABLE inbox_counts (
    account TEXT NOT NULL, slot INTEGER NOT NULL,
    total INTEGER NOT NULL DEFAULT 0 CHECK(total>=0),
    unread INTEGER NOT NULL DEFAULT 0 CHECK(unread BETWEEN 0 AND total),
    PRIMARY KEY (account,slot),
    FOREIGN KEY (account,slot) REFERENCES projection_accounts ON DELETE CASCADE
);
INSERT INTO inbox_counts(account,slot) SELECT account,slot FROM inbox_build;
CREATE TRIGGER inbox_initialize AFTER INSERT ON projection_accounts BEGIN
    INSERT INTO inbox_counts(account,slot) VALUES(NEW.creator_account_id,NEW.projection_slot);
END;

CREATE TABLE inbox_order (
    account TEXT NOT NULL, slot INTEGER NOT NULL, cid TEXT NOT NULL,
    rank BLOB NOT NULL, unread INTEGER NOT NULL CHECK(unread IN (0,1)),
    PRIMARY KEY (account,slot,cid),
    FOREIGN KEY (account,slot,cid) REFERENCES conversation_summaries ON DELETE CASCADE
);
CREATE INDEX inbox_all ON inbox_order(account,slot,rank,cid);
CREATE INDEX inbox_unread ON inbox_order(account,slot,unread,rank,cid);

CREATE TRIGGER inbox_count_add AFTER INSERT ON inbox_order BEGIN
    UPDATE inbox_counts SET total=total+1, unread=unread+NEW.unread
    WHERE account=NEW.account AND slot=NEW.slot;
END;
CREATE TRIGGER inbox_count_remove AFTER DELETE ON inbox_order BEGIN
    UPDATE inbox_counts SET total=total-1, unread=unread-OLD.unread
    WHERE account=OLD.account AND slot=OLD.slot;
END;

CREATE VIEW inbox_source AS
SELECT creator_account_id AS account, projection_slot AS slot, conversation_id AS cid,
       inbox_rank(document_json) AS rank, json_extract(document_json,'$.unread_count')>0 AS unread
FROM conversation_summaries;

CREATE TRIGGER inbox_insert AFTER INSERT ON conversation_summaries BEGIN
    INSERT INTO inbox_order SELECT * FROM inbox_source
    WHERE account=NEW.creator_account_id AND slot=NEW.projection_slot AND cid=NEW.conversation_id;
END;
CREATE TRIGGER inbox_update AFTER UPDATE ON conversation_summaries
WHEN OLD.document_json<>NEW.document_json OR OLD.creator_account_id<>NEW.creator_account_id
     OR OLD.projection_slot<>NEW.projection_slot OR OLD.conversation_id<>NEW.conversation_id
BEGIN
    DELETE FROM inbox_order
    WHERE account=OLD.creator_account_id AND slot=OLD.projection_slot AND cid=OLD.conversation_id;
    INSERT INTO inbox_order SELECT * FROM inbox_source
    WHERE account=NEW.creator_account_id AND slot=NEW.projection_slot AND cid=NEW.conversation_id;
END;
