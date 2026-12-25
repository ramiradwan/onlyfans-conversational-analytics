-- One row per analyzed message, with sums that change in the same statement as the row.
-- The messages are in another file. message_analysis_accounts says which state of them the
-- rows belong to, and only app/analytics/message_analysis reads or writes these tables.
-- Scores and confidences are whole millionths, times whole microseconds since 1970 in UTC.

CREATE TABLE message_analysis_accounts (
    account_no INTEGER PRIMARY KEY,
    account_ref BLOB NOT NULL UNIQUE CHECK (length(account_ref)=32),
    -- The newest state of the messages that any row was read from.
    epoch BLOB NOT NULL, revision INTEGER NOT NULL, mark BLOB NOT NULL,
    -- Every change up to this revision is in the rows.
    applied INTEGER NOT NULL,
    -- The last row number that was compared with an exchanged messages file. NULL when no comparison is due.
    compared INTEGER,
    -- The filler goes from the newest message to the oldest. NULL as filling means that nothing is left to do.
    filling TEXT CHECK (filling IN ('missing','renewed')),
    fill_sent_at TEXT, fill_place INTEGER,
    fill_done INTEGER NOT NULL DEFAULT 0, fill_total INTEGER NOT NULL DEFAULT 0,
    analyzer_no INTEGER,
    -- Messages sent up to this moment have no row because of their age.
    expired_at INTEGER NOT NULL DEFAULT 0,
    -- The daily check: the day of its last start, its stage, the last key it finished and what it had to repair so far.
    check_day INTEGER, check_stage INTEGER, checked INTEGER,
    repairs INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE message_analysis_analyzers (
    analyzer_no INTEGER PRIMARY KEY,
    config_digest TEXT NOT NULL UNIQUE
);
CREATE TABLE message_analysis_chats (
    chat_no INTEGER PRIMARY KEY,
    account_no INTEGER NOT NULL,
    conversation_ref BLOB NOT NULL CHECK (length(conversation_ref)=32),
    participant_ref BLOB NOT NULL CHECK (length(participant_ref)=32),
    UNIQUE (account_no,conversation_ref)
);
CREATE INDEX message_analysis_people ON message_analysis_chats(account_no,participant_ref);

-- place is the message's row number in the messages file. SQLite can give the number of a removed message to a new one.
-- previous_inbound and since_previous_us describe the order of the chat's rows. They are NULL for the first one.
CREATE TABLE message_analysis (
    place INTEGER PRIMARY KEY,
    account_no INTEGER NOT NULL, chat_no INTEGER NOT NULL, analyzer_no INTEGER NOT NULL,
    at INTEGER NOT NULL, stream_epoch INTEGER NOT NULL, source_seq INTEGER NOT NULL, message_id TEXT NOT NULL,
    inbound INTEGER NOT NULL CHECK (inbound IN (0,1)),
    sentiment INTEGER NOT NULL CHECK (sentiment IN (-1,0,1)), score INTEGER NOT NULL,
    confidence INTEGER NOT NULL,
    state TEXT NOT NULL, state_confidence INTEGER NOT NULL,
    previous_inbound INTEGER, since_previous_us INTEGER
);
CREATE UNIQUE INDEX message_analysis_order ON message_analysis(chat_no,at,stream_epoch,source_seq,message_id,place);
CREATE INDEX message_analysis_time ON message_analysis(account_no,at,previous_inbound,inbound,since_previous_us,score,confidence);

-- kind: 1 topic, 2 entity. The label of a topic comes from the fixed list of categories.
CREATE TABLE message_analysis_subjects (
    subject_no INTEGER PRIMARY KEY,
    account_no INTEGER NOT NULL,
    kind INTEGER NOT NULL CHECK (kind IN (1,2)),
    subject_ref BLOB NOT NULL CHECK (length(subject_ref)=32),
    category TEXT NOT NULL, label TEXT CHECK ((label IS NULL)=(kind=2)),
    messages INTEGER NOT NULL DEFAULT 0,
    UNIQUE (account_no,subject_ref)
);
CREATE INDEX message_analysis_subject_kinds ON message_analysis_subjects(account_no,kind,messages);

-- The mentions of a message are written before its row, and the row's triggers count them.
CREATE TABLE message_analysis_mentions (
    place INTEGER NOT NULL, occurrence INTEGER NOT NULL,
    subject_no INTEGER NOT NULL, confidence INTEGER NOT NULL,
    PRIMARY KEY (place,occurrence)
) WITHOUT ROWID;

-- Messages that should have a row and have none, because their analysis failed or wasn't allowed yet.
CREATE TABLE message_analysis_missing (
    place INTEGER PRIMARY KEY,
    account_no INTEGER NOT NULL,
    conversation_ref BLOB NOT NULL CHECK (length(conversation_ref)=32),
    at INTEGER NOT NULL,
    failed INTEGER NOT NULL CHECK (failed IN (0,1))
);
CREATE INDEX message_analysis_missing_accounts ON message_analysis_missing(account_no,failed);
CREATE INDEX message_analysis_missing_chats ON message_analysis_missing(account_no,conversation_ref);
CREATE INDEX message_analysis_missing_time ON message_analysis_missing(account_no,at,failed);

-- scope: 0 the account (key 0), 1 a chat (chat_no), 2 a UTC day (days since 1970).
-- A run starts with a message whose previous one has the other direction or doesn't exist.
-- A crossing is an outbound message whose previous one is inbound.
CREATE TABLE message_analysis_sums (
    account_no INTEGER NOT NULL, scope INTEGER NOT NULL, key INTEGER NOT NULL,
    messages INTEGER NOT NULL, inbound INTEGER NOT NULL,
    runs INTEGER NOT NULL, inbound_runs INTEGER NOT NULL, crossings INTEGER NOT NULL, crossing_us INTEGER NOT NULL,
    score INTEGER NOT NULL, confidence INTEGER NOT NULL, topic_confidence INTEGER NOT NULL, state_confidence INTEGER NOT NULL,
    positive INTEGER NOT NULL, neutral INTEGER NOT NULL, negative INTEGER NOT NULL,
    PRIMARY KEY (account_no,scope,key)
) WITHOUT ROWID;
-- kind: 1 topics by category, 2 entities by category, 3 states
CREATE TABLE message_analysis_label_sums (
    account_no INTEGER NOT NULL, scope INTEGER NOT NULL, key INTEGER NOT NULL,
    kind INTEGER NOT NULL, name TEXT NOT NULL, mentions INTEGER NOT NULL,
    PRIMARY KEY (account_no,scope,key,kind,name)
) WITHOUT ROWID;

-- What one row adds to its three sums.
CREATE VIEW message_analysis_keys AS
SELECT m.place,m.account_no,k.scope,CASE k.scope WHEN 0 THEN 0 WHEN 1 THEN m.chat_no ELSE m.at/86400000000 END AS key
FROM message_analysis m CROSS JOIN (SELECT 0 AS scope UNION ALL SELECT 1 UNION ALL SELECT 2) k;

CREATE VIEW message_analysis_parts AS
SELECT place,k.account_no,k.scope,k.key,1 AS messages,m.inbound,
    m.previous_inbound IS NOT m.inbound AS runs,
    m.inbound AND m.previous_inbound IS NOT 1 AS inbound_runs,
    m.previous_inbound IS 1 AND NOT m.inbound AS crossings,
    CASE WHEN m.previous_inbound IS 1 AND NOT m.inbound THEN m.since_previous_us ELSE 0 END AS crossing_us,
    m.score,m.confidence,
    (SELECT ifnull(sum(x.confidence),0) FROM message_analysis_mentions x JOIN message_analysis_subjects s USING (subject_no)
        WHERE x.place=m.place AND s.kind=1) AS topic_confidence,
    m.state_confidence,m.sentiment=1 AS positive,m.sentiment=0 AS neutral,m.sentiment=-1 AS negative
FROM message_analysis_keys k JOIN message_analysis m USING (place);

CREATE VIEW message_analysis_label_parts AS
SELECT place,k.account_no,k.scope,k.key,3 AS kind,m.state AS name
FROM message_analysis_keys k JOIN message_analysis m USING (place)
UNION ALL SELECT place,k.account_no,k.scope,k.key,s.kind,s.category
FROM message_analysis_keys k JOIN message_analysis_mentions x USING (place) JOIN message_analysis_subjects s USING (subject_no);

CREATE TRIGGER message_analysis_added AFTER INSERT ON message_analysis
BEGIN
    INSERT INTO message_analysis_sums SELECT account_no,scope,key,
        messages,inbound,runs,inbound_runs,crossings,crossing_us,score,confidence,topic_confidence,state_confidence,
        positive,neutral,negative
    FROM message_analysis_parts WHERE place=NEW.place
    ON CONFLICT DO UPDATE SET
        messages=messages+excluded.messages,inbound=inbound+excluded.inbound,runs=runs+excluded.runs,
        inbound_runs=inbound_runs+excluded.inbound_runs,crossings=crossings+excluded.crossings,
        crossing_us=crossing_us+excluded.crossing_us,score=score+excluded.score,
        confidence=confidence+excluded.confidence,topic_confidence=topic_confidence+excluded.topic_confidence,
        state_confidence=state_confidence+excluded.state_confidence,positive=positive+excluded.positive,
        neutral=neutral+excluded.neutral,negative=negative+excluded.negative;
    INSERT INTO message_analysis_label_sums SELECT account_no,scope,key,kind,name,count(*)
    FROM message_analysis_label_parts WHERE place=NEW.place GROUP BY account_no,scope,key,kind,name
    ON CONFLICT DO UPDATE SET mentions=mentions+excluded.mentions;
    UPDATE message_analysis_subjects SET messages=messages+1
    WHERE subject_no IN (SELECT subject_no FROM message_analysis_mentions WHERE place=NEW.place);
    UPDATE message_analysis SET previous_inbound=NEW.inbound,since_previous_us=at-NEW.at WHERE place=(
        SELECT place FROM message_analysis WHERE chat_no=NEW.chat_no
            AND (at,stream_epoch,source_seq,message_id,place)>(NEW.at,NEW.stream_epoch,NEW.source_seq,NEW.message_id,NEW.place)
        ORDER BY at,stream_epoch,source_seq,message_id,place LIMIT 1);
END;

-- The row after an added or removed one gets another predecessor.
CREATE TRIGGER message_analysis_reordered AFTER UPDATE OF previous_inbound,since_previous_us ON message_analysis
BEGIN
    UPDATE message_analysis_sums SET
        runs=runs+(NEW.previous_inbound IS NOT NEW.inbound)-(OLD.previous_inbound IS NOT NEW.inbound),
        inbound_runs=inbound_runs+(NEW.inbound AND NEW.previous_inbound IS NOT 1)-(NEW.inbound AND OLD.previous_inbound IS NOT 1),
        crossings=crossings+(NEW.previous_inbound IS 1 AND NOT NEW.inbound)-(OLD.previous_inbound IS 1 AND NOT NEW.inbound),
        crossing_us=crossing_us+CASE WHEN NEW.previous_inbound IS 1 AND NOT NEW.inbound THEN NEW.since_previous_us ELSE 0 END
            -CASE WHEN OLD.previous_inbound IS 1 AND NOT NEW.inbound THEN OLD.since_previous_us ELSE 0 END
    WHERE (account_no,scope,key) IN (SELECT account_no,scope,key FROM message_analysis_keys WHERE place=NEW.place);
END;

CREATE TRIGGER message_analysis_leaving BEFORE DELETE ON message_analysis
BEGIN
    INSERT INTO message_analysis_sums SELECT account_no,scope,key,
        -messages,-inbound,-runs,-inbound_runs,-crossings,-crossing_us,-score,-confidence,-topic_confidence,
        -state_confidence,-positive,-neutral,-negative
    FROM message_analysis_parts WHERE place=OLD.place
    ON CONFLICT DO UPDATE SET
        messages=messages+excluded.messages,inbound=inbound+excluded.inbound,runs=runs+excluded.runs,
        inbound_runs=inbound_runs+excluded.inbound_runs,crossings=crossings+excluded.crossings,
        crossing_us=crossing_us+excluded.crossing_us,score=score+excluded.score,
        confidence=confidence+excluded.confidence,topic_confidence=topic_confidence+excluded.topic_confidence,
        state_confidence=state_confidence+excluded.state_confidence,positive=positive+excluded.positive,
        neutral=neutral+excluded.neutral,negative=negative+excluded.negative;
    DELETE FROM message_analysis_sums WHERE messages=0
        AND (account_no,scope,key) IN (SELECT account_no,scope,key FROM message_analysis_keys WHERE place=OLD.place);
    INSERT INTO message_analysis_label_sums SELECT account_no,scope,key,kind,name,-count(*)
    FROM message_analysis_label_parts WHERE place=OLD.place GROUP BY account_no,scope,key,kind,name
    ON CONFLICT DO UPDATE SET mentions=mentions+excluded.mentions;
    DELETE FROM message_analysis_label_sums WHERE mentions=0
        AND (account_no,scope,key) IN (SELECT account_no,scope,key FROM message_analysis_keys WHERE place=OLD.place);
    UPDATE message_analysis_subjects SET messages=messages-1
    WHERE subject_no IN (SELECT subject_no FROM message_analysis_mentions WHERE place=OLD.place);
    DELETE FROM message_analysis_subjects WHERE messages=0
        AND subject_no IN (SELECT subject_no FROM message_analysis_mentions WHERE place=OLD.place);
    DELETE FROM message_analysis_mentions WHERE place=OLD.place;
END;

CREATE TRIGGER message_analysis_removed AFTER DELETE ON message_analysis
BEGIN
    UPDATE message_analysis SET (previous_inbound,since_previous_us)=(
        SELECT p.inbound,message_analysis.at-p.at FROM message_analysis p WHERE p.chat_no=OLD.chat_no
            AND (p.at,p.stream_epoch,p.source_seq,p.message_id,p.place)<(OLD.at,OLD.stream_epoch,OLD.source_seq,OLD.message_id,OLD.place)
        ORDER BY p.at DESC,p.stream_epoch DESC,p.source_seq DESC,p.message_id DESC,p.place DESC LIMIT 1)
    WHERE place=(SELECT place FROM message_analysis WHERE chat_no=OLD.chat_no
            AND (at,stream_epoch,source_seq,message_id,place)>(OLD.at,OLD.stream_epoch,OLD.source_seq,OLD.message_id,OLD.place)
        ORDER BY at,stream_epoch,source_seq,message_id,place LIMIT 1);
    DELETE FROM message_analysis_chats WHERE chat_no=OLD.chat_no
        AND NOT EXISTS (SELECT 1 FROM message_analysis WHERE chat_no=OLD.chat_no);
END;
