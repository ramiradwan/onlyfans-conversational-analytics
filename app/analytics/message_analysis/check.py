"""Once a day, analyze every message again and compare it with its row, then every sum with the rows it stands for.

A difference is repaired and counted. Neither the log nor the counter says which message it was.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
import json
import logging
from math import inf
from typing import Any

from app.analytics.message_analysis.position import Group, Outcome, Work, places_of
from app.persistence.deletion_scope import DAY_US
from app.analytics.message_analysis.rows import Row, read_rows

logger = logging.getLogger(__name__)

MESSAGES, CHATS = 200, 100
ALL = 1 << 60
ROWS_STAGE, CHATS_STAGE, DAYS_STAGE, ACCOUNT_STAGE = range(4)
_SUMS = ("messages", "inbound", "runs", "inbound_runs", "crossings", "crossing_us", "score", "confidence",
         "topic_confidence", "state_confidence", "positive", "neutral", "negative")
_ADDED = ",".join(f"sum(p.{name})" for name in _SUMS)
_ORDER = "PARTITION BY chat_no ORDER BY at,stream_epoch,source_seq,message_id,place"


def plan_check(source, db, work: Work, analyzer_no: int, analyze: Callable[[Iterable[int]], dict[int, Outcome]]) -> Group:
    """The next group of a check. The caller asks for it until the check of the day is done."""
    stage = work.position["check_stage"]
    if stage is None:
        today = work.now // DAY_US
        return Group(work, position=lambda count: dict(check_day=today, check_stage=ROWS_STAGE, checked=-1), can_rest=True)
    if stage == ROWS_STAGE:
        return _check_rows(source, db, work, analyzer_no, analyze)
    if stage == CHATS_STAGE:
        return _check_chats(db, work)
    if stage == DAYS_STAGE:
        return _check_days(db, work)
    return _check_account(db, work)


def _repaired(work: Work, count: int) -> dict[str, Any]:
    if not count:
        return {}
    logger.warning("message_analysis_repaired differences=%d", count)
    return dict(repairs=work.position["repairs"] + count)


def _check_rows(source, db, work: Work, analyzer_no: int, analyze) -> Group:
    after = work.position["checked"]
    messages = places_of(source, """SELECT rowid FROM account_messages WHERE rowid>? AND +creator_account_id=? AND is_deleted=0
        ORDER BY rowid LIMIT ?""", after, work.head.account, MESSAGES)
    # A full page cannot include any later row. Don't scan ahead for one when messages have no analysis.
    through = messages[-1] if len(messages) == MESSAGES else inf
    places = places_of(db, """SELECT place FROM message_analysis WHERE place>? AND place<=? AND +account_no=?
        ORDER BY place LIMIT ?""", after, through, work.account_no, MESSAGES)
    page = sorted(set(messages).union(places))[:MESSAGES]
    stored = read_rows(db, page)
    missing = set(places_of(db, "SELECT place FROM message_analysis_missing WHERE place IN (SELECT value FROM json_each(?))",
                            json.dumps(page)))
    wrong = []
    for place, outcome in analyze(page).items():
        account_no, version, row = stored.get(place, (None, None, None))
        if isinstance(outcome, Row):
            same = (account_no, version, row) == (work.account_no, analyzer_no, outcome)
        else:
            same = account_no != work.account_no and (outcome is None or place in missing)
        if not same:
            wrong.append((place, outcome))

    def position(count):
        if not page:
            return dict(check_stage=CHATS_STAGE, checked=0)
        return _repaired(work, count) | dict(checked=page[-1] if count == len(wrong) else wrong[count - 1][0])

    return Group(work, wrong, position, can_rest=True)


def _check_chats(db, work: Work) -> Group:
    account_no, low = work.account_no, work.position["checked"]
    chats = db.execute("""SELECT chat_no,EXISTS (SELECT 1 FROM message_analysis m WHERE m.chat_no=c.chat_no)
        FROM message_analysis_chats c WHERE chat_no>? AND +account_no=? ORDER BY chat_no LIMIT ?""",
        (low, account_no, CHATS)).fetchall()
    last = len(chats) < CHATS
    high = ALL if last else chats[-1][0]
    empty = [chat for chat, used in chats if not used]
    disordered = [tuple(row) for row in db.execute(f"""SELECT before,since,place FROM (
            SELECT place,previous_inbound,since_previous_us,lag(inbound) OVER chat AS before,at-lag(at) OVER chat AS since
            FROM message_analysis WHERE chat_no>? AND chat_no<=? AND +account_no=? WINDOW chat AS ({_ORDER}))
        WHERE previous_inbound IS NOT before OR since_previous_us IS NOT since""", (low, high, account_no))]
    if disordered or empty:
        # The sums follow the order of the rows, so they are compared in the next group.
        def reorder(db):
            db.executemany("UPDATE message_analysis SET previous_inbound=?,since_previous_us=? WHERE place=?", disordered)
            db.executemany("DELETE FROM message_analysis_chats WHERE chat_no=?", [(chat,) for chat in empty])
        return Group(work, position=lambda count: _repaired(work, len(disordered) + len(empty)), also=reorder, can_rest=True)
    return _check_sums(db, work, 1, low + 1, high, "+account_no=? AND chat_no BETWEEN ? AND ?", (low + 1, high),
                       dict(check_stage=DAYS_STAGE, checked=-ALL) if last else dict(checked=high))


def _check_days(db, work: Work) -> Group:
    low = work.position["checked"]
    first = db.execute("SELECT min(at) FROM message_analysis WHERE account_no=? AND at>=?",
                       (work.account_no, max(low, 0) * DAY_US)).fetchone()[0]
    high = ALL if first is None else first // DAY_US
    times = (1, 0) if first is None else (high * DAY_US, (high + 1) * DAY_US - 1)
    return _check_sums(db, work, 2, low, high, "account_no=? AND at BETWEEN ? AND ?", times,
                       dict(check_stage=ACCOUNT_STAGE, checked=0) if first is None else dict(checked=high + 1))


def _check_sums(db, work: Work, scope: int, low: int, high: int, where: str, values: tuple[int, int], then: dict) -> Group:
    """Compare the sums with these keys with the rows they stand for."""
    rows = f"place IN (SELECT place FROM message_analysis WHERE {where}) AND scope=?"
    sums = {row[0]: tuple(row)[1:] for row in db.execute(
        f"SELECT key,{_ADDED} FROM message_analysis_parts p WHERE {rows} GROUP BY key", (work.account_no, *values, scope))}
    labels = {tuple(row)[:3]: row[3] for row in db.execute(
        f"SELECT key,kind,name,count(*) FROM message_analysis_label_parts WHERE {rows} GROUP BY key,kind,name",
        (work.account_no, *values, scope))}
    return _repair_sums(db, work, scope, low, high, sums, labels, then)


def _check_account(db, work: Work) -> Group:
    """The sums of the days are right by now, so the account's are added up from them."""
    account_no = work.account_no
    sums = {0: tuple(row) for row in db.execute(f"SELECT {_ADDED} FROM message_analysis_sums p WHERE account_no=? AND scope=2",
                                                (account_no,)) if row[0]}
    labels = {(0, kind, name): count for kind, name, count in db.execute("""SELECT kind,name,sum(mentions)
        FROM message_analysis_label_sums WHERE account_no=? AND scope=2 GROUP BY kind,name""", (account_no,))}
    miscounted = [tuple(row) for row in db.execute("""SELECT ifnull(used,0),s.subject_no FROM message_analysis_subjects s LEFT JOIN (
            SELECT subject_no,count(DISTINCT place) AS used FROM message_analysis_mentions GROUP BY subject_no) USING (subject_no)
        WHERE s.account_no=? AND s.messages IS NOT ifnull(used,0)""", (account_no,))]
    return _repair_sums(db, work, 0, 0, 0, sums, labels, dict(check_stage=None, checked=None), miscounted)


def _repair_sums(db, work: Work, scope: int, low: int, high: int, sums: dict, labels: dict, then: dict, miscounted=()) -> Group:
    keys = work.account_no, scope, low, high
    stored = {row[0]: tuple(row)[1:] for row in db.execute(f"""SELECT key,{','.join(_SUMS)} FROM message_analysis_sums
        WHERE account_no=? AND scope=? AND key BETWEEN ? AND ?""", keys)}
    stored_labels = {tuple(row)[:3]: row[3] for row in db.execute("""SELECT key,kind,name,mentions FROM message_analysis_label_sums
        WHERE account_no=? AND scope=? AND key BETWEEN ? AND ?""", keys)}
    wrong = {key for key in sums.keys() | stored.keys() if sums.get(key) != stored.get(key)}
    wrong |= {name[0] for name in labels.keys() | stored_labels.keys() if labels.get(name) != stored_labels.get(name)}

    def replace(db):
        for key in wrong:
            for table in ("message_analysis_sums", "message_analysis_label_sums"):
                db.execute(f"DELETE FROM {table} WHERE account_no=? AND scope=? AND key=?", (*keys[:2], key))
            if key in sums:
                db.execute(f"INSERT INTO message_analysis_sums VALUES (?,?,?{',?' * len(_SUMS)})", (*keys[:2], key, *sums[key]))
        db.executemany("INSERT INTO message_analysis_label_sums VALUES (?,?,?,?,?,?)",
                       [(*keys[:2], *name, count) for name, count in labels.items() if name[0] in wrong])
        if miscounted:
            db.executemany("UPDATE message_analysis_subjects SET messages=? WHERE subject_no=?", miscounted)
            db.execute("DELETE FROM message_analysis_subjects WHERE account_no=? AND messages=0", keys[:1])

    return Group(work, position=lambda count: then | _repaired(work, len(wrong) + len(miscounted)), also=replace, can_rest=True)
