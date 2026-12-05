"""Retirement fences for canonical-origin findings, including retained snapshots."""


from contextlib import nullcontext
import json


from app.persistence.contributions import OriginCheckerUnavailable as OriginCheckerUnavailable


def origin_live(db, account_ref, record_digest):
    if db.execute('PRAGMA user_version').fetchone()[0] < 34:
        return True
    rows = db.execute('SELECT nlp_origin_live(canonical_store_id,contribution_id,manifest_sha256,account_ref,record_digest) '
                      'FROM nlp_record_origins WHERE account_ref=? AND record_digest=?', (account_ref, record_digest)).fetchall()
    if not rows:
        return True
    if any(row[0] is None for row in rows):
        raise OriginCheckerUnavailable('nlp_origin_checker_unavailable')
    return any(row[0] == 1 for row in rows)


def live_origin_page(db, account_ref, keys, check):
    """Legacy rows have no origins. Every named canonical owner must answer."""
    check()
    if db.execute('PRAGMA user_version').fetchone()[0] < 34:
        return {}
    rows = db.execute(
        'SELECT o.record_digest, nlp_origin_live(o.canonical_store_id,o.contribution_id,o.manifest_sha256,'
        'o.account_ref,o.record_digest) FROM json_each(?) AS wanted CROSS JOIN nlp_record_origins o '
        'WHERE o.account_ref=? AND o.record_digest=wanted.value', (json.dumps(keys), account_ref))
    result = {}
    for key, live in rows:
        check()
        if live is None:
            raise OriginCheckerUnavailable('nlp_origin_checker_unavailable')
        result[key] = live == 1 or result.get(key, False)
    check()
    return result


def require_snapshot_origins(db, account_ref, keys, check=lambda: None):
    with getattr(db, 'origin_snapshot', nullcontext)(check):
        for start in range(0, len(keys), 64):
            outcomes = live_origin_page(db, account_ref, keys[start:start + 64], check)
            if not all(outcomes.values()):
                raise ValueError('nlp_origin_retired')
