"""Read the question's witnessed projection and its stored facts."""

import json

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import timedelta

from app.analytics.errors import ProjectionUnavailable
from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS
from app.analytics.identity import token_identity
from app.analytics.opaque_refs import account_ref
from app.analytics.query_contracts import QuestionSnapshot, utc_instant
from app.analytics.query_sql import bounded_sql


@dataclass(frozen=True)
class Reading:
    """Account progress is independent of the stored per-conversation evidence."""

    complete: bool = False
    confirmed_through: str | None = None


def reading(connection, account, *, publication=None, recorded=None):
    # Detached restores can still read a catalog from before catch-up proof.
    if connection.execute("PRAGMA user_version").fetchone()[0] < 42:
        return Reading()
    # Read the source token and proof together. Even a change at the same
    # revision can make a newer proof unsafe for a published selection.
    row = connection.execute("""SELECT a.canonical_revision,t.token,
            g.closed_at IS NOT NULL AND g.inventory_ended_at IS NOT NULL AND g.total=g.complete,
            c.confirmed_through
        FROM account_heads a JOIN analytics_source_tokens t USING(creator_account_id)
        JOIN account_coverage_heads h USING(creator_account_id)
        JOIN reading_progress g ON g.creator_account_id=h.creator_account_id
            AND g.generation_id=h.active_generation_id
        LEFT JOIN message_catchup c ON c.creator_account_id=g.creator_account_id
        WHERE a.creator_account_id=?""", (account,)).fetchone()
    if row is None:
        return Reading()
    if publication is not None and (row[0] != publication["canonical_revision"]
            or token_identity(row[0], row[1]).content_digest != publication["canonical_content_digest"]):
        return Reading(**recorded) if recorded else Reading()
    return Reading(bool(row[2]), row[3])


class PublicationAdvanced(ProjectionUnavailable):
    """A later revision replaced the selection without a change in safety scope."""


def refuse_replaced(previous, current):
    if current and current["canonical_revision"] > previous["canonical_revision"]:
        before = json.loads(previous["canonical_high_water_json"]).get("cut")
        after = json.loads(current["canonical_high_water_json"]).get("cut")
        if before and before == after:
            raise PublicationAdvanced()
    raise ProjectionUnavailable()


def published_snapshot(store, account, identity, budget, *, connection=None):
    partition = account_ref(account)
    budget.check()
    with store.database.read() if connection is None else nullcontext(connection) as db:
        with bounded_sql(db, budget):
            scope = identity if getattr(identity, "published", False) else None
            if scope is not None and getattr(scope, "pinned", None) is not None:
                generation = scope.pinned
            else:
                if scope is not None and connection is not None:
                    # A live statement pins this read-only connection's snapshot.
                    scope.pin = db.execute("SELECT generation_id FROM projection_generations "
                                           "WHERE creator_account_id=? AND status='active'", (partition,))
                generation = db.execute("SELECT * FROM projection_generations "
                    "WHERE creator_account_id=? AND status='active'", (partition,)).fetchone()
            if generation is None or '+nlp.snapshot.v1' in generation['pipeline_revision']:
                raise ProjectionUnavailable()
            intent = store.activation.get(generation["generation_id"])
            if (not store._intent_matches(generation, intent, require_completed=True)
                    or intent.creator_account_id != account):
                raise ProjectionUnavailable()
            watermark = json.loads(generation["canonical_high_water_json"])
            cut = watermark.get("cut")
            if scope is not None and cut:
                from app.analytics.query_canonical import retained_membership
                from app.analytics.source_tokens import check_published_cut
                check_published_cut(scope.connection, account, generation["canonical_revision"], cut,
                    conversation=scope.conversation, budget=budget,
                    membership=retained_membership(db, generation["generation_id"], account, budget))
                scope.pinned, scope.analytics = generation, db
                scope.removals = watermark.get("removals", ())
                scope.recorded_reading = watermark.get("reading")
                scope.cut = tuple(cut)
            else:
                current = scope.identity if scope is not None else identity
                if (current is None or generation["canonical_revision"] != current.revision
                        or generation["canonical_content_digest"] != current.content_digest):
                    raise ProjectionUnavailable(availability="building")
            if scope is not None and getattr(scope, "metadata", None) is not None:
                active = db.execute("""SELECT generation_id,canonical_revision,canonical_high_water_json
                    FROM projection_generations WHERE creator_account_id=? AND status='active'""",
                    (partition,)).fetchone()
                if not active or active["generation_id"] != generation["generation_id"]:
                    refuse_replaced(generation, active)
                return scope.metadata
            row = db.execute("""SELECT projection_digest AS content_digest,
                projection_generation AS sequence, source_message_count AS messages, first_source
                FROM projection_query_metadata WHERE creator_account_id=? AND generation_id=?""",
                (partition, generation["generation_id"])).fetchone()
            if row is None or row["content_digest"] != generation["projection_digest"]:
                raise ProjectionUnavailable(availability="error")
            budget.check()
            messages = row["messages"]
            if scope is not None and scope.conversation and cut:
                from app.analytics.graph_analysis_facts import binary
                messages = db.execute("""SELECT coalesce((SELECT json_extract(metrics,'$.message_count')
                    FROM selected_analysis_metrics WHERE generation_id=? AND conversation_ref=?),0)""",
                    (generation["generation_id"], binary(scope.conversation))).fetchone()[0]
            snapshot = QuestionSnapshot(account_ref=partition, source_revision=generation["canonical_revision"],
                projection_generation=row["sequence"], generation_id=generation["generation_id"],
                canonical_content_digest=generation["canonical_content_digest"],
                projection_digest=generation["projection_digest"],
                derived_at=generation["activated_at"], source_message_count=messages,
                retention_due_at=(utc_instant(row["first_source"])
                    + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS)) if row["first_source"] else None)
    budget.check()
    result = snapshot, generation["pipeline_revision"], generation["pipeline_config_digest"]
    if scope is not None and cut:
        scope.metadata = result
    return result

def published_pricing(store, account, snapshot, references, budget):
    """Read stored topic relationships without classifying text during a query."""

    from app.analytics.graph_projection import stable_node_id
    from app.analytics.opaque_refs import topic_ref
    from app.models.analytics import GraphNodeKind

    partition = account_ref(account)
    if partition != snapshot.account_ref:
        raise ProjectionUnavailable()
    topic = topic_ref(account, "pricing")
    result = {}
    with store.database.read() as db, bounded_sql(db, budget):
        if not db.in_transaction:
            db.execute("BEGIN")
        layout = db.execute(
            "SELECT * FROM projection_generations WHERE generation_id=? AND creator_account_id=?",
            (snapshot.generation_id, partition),
        ).fetchone()
        if layout is not None and "graph_layout" in layout.keys() and layout["graph_layout"] == "analysis":
            from app.analytics.graph_analysis_reader import selected_pricing

            refs = list(dict.fromkeys(references))
            for offset in range(0, len(refs), 64):
                batch = refs[offset:offset+64]
                budget.consume(len(batch))
                result.update(selected_pricing(db, snapshot.generation_id, partition, topic, batch))
            return result
        topic = stable_node_id(partition, GraphNodeKind.TOPIC, topic)
        nodes = {stable_node_id(partition, GraphNodeKind.MESSAGE, ref): ref for ref in references}
        ids = list(nodes)
        for offset in range(0, len(ids), 64):
            batch = ids[offset:offset+64]
            budget.consume(len(batch))
            placeholders = ",".join("?" for _ in batch)
            rows = db.execute("""SELECT n.node_id, EXISTS (
                SELECT 1 FROM graph_edges AS e
                WHERE e.creator_account_id=n.creator_account_id AND e.generation_id=n.generation_id
                  AND e.source_id=n.node_id AND e.relation='mentions_topic' AND e.target_id=?) AS pricing
                FROM graph_nodes AS n WHERE n.creator_account_id=? AND n.generation_id=?
                  AND n.kind='message' AND n.node_id IN (""" + placeholders + ")",
                (topic, partition, snapshot.generation_id, *batch)).fetchall()
            for row in rows:
                result[nodes[row["node_id"]]] = "positive" if row["pricing"] else "negative"
    return result
