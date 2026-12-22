"""Committed markers for active analytics readers."""


def publication_heads(database, account, *, now, schedule=None, stage=None, deleting=False):
    """Read both activation markers from one committed snapshot."""
    from hashlib import sha256
    from app.analytics.opaque_refs import account_ref

    ref = account_ref(account)
    with database.read_snapshot(existing_only=True) as db:
        row = db.execute("""
            SELECT s.store_id, g.generation_id, g.witness_sequence,
                   r.publication_id, r.publication_revision, r.complete, r.availability,
                   EXISTS(SELECT 1 FROM nlp_erasure_state WHERE account_ref=? AND phase!='complete'),
                   r.earliest_expiry
            FROM projection_store_identity s
            LEFT JOIN projection_generations g ON g.creator_account_id=? AND g.status='active'
            LEFT JOIN nlp_report_state r ON r.account_ref=?
            WHERE s.singleton=1
        """, (ref, ref, ref)).fetchone()
        if stage:
            state = db.execute("""
                SELECT a.mode,a.selection_epoch,a.scan_complete,a.progress_unknown>0,
                       a.progress_total=a.progress_assessed+a.progress_partial+a.progress_unreadable,
                       e.phase
                FROM nlp_accounts a LEFT JOIN nlp_erasure_state e USING(account_ref)
                WHERE a.account_ref=?
            """, (ref,)).fetchone()
            stage((deleting or bool(row and row[-2]), *state, row[3] if state[4] and row else None)
                  if state else (deleting or bool(row and row[-2]),))
    if not row:
        return None

    def marker(values):
        return sha256(repr((row[0], ref, *values)).encode()).hexdigest()

    due = row[-1]
    remaining = None if due is None else due - now
    if schedule and remaining is not None and remaining > 0:
        schedule(remaining)
    return dict(metrics=marker(row[1:3]), findings=marker((deleting, *row[3:], remaining is not None and remaining <= 0)))
