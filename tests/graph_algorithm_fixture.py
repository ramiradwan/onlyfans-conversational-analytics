"""Exercise graph results persisted by earlier releases."""

from datetime import datetime, timezone

from app.models.analytics import GraphCentralityResult


def seed_legacy_metric(database, partition, result):
    kind = "centrality" if isinstance(result, GraphCentralityResult) else "community"
    with database.transaction() as db:
        inserted = db.execute("""
            INSERT INTO graph_algorithm_metrics (
                generation_id, creator_account_id, metric_kind, algorithm, parameter_hash, result_json,
                computed_at, activation_intent_id, witness_sequence, publication_epoch
            )
            SELECT generation_id, creator_account_id, ?, ?, ?, ?, ?, activation_intent_id,
                   witness_sequence, publication_epoch FROM projection_generations
            WHERE creator_account_id=? AND status='active'
            """, (kind, result.algorithm, result.parameter_hash, result.model_dump_json(),
                  datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), partition))
        assert inserted.rowcount == 1
