"""Reconcile bounded message observations without changing canonical text identity."""

import json


_STATES = ("unavailable", "absent", "null", "no-id", "null-id", "unsupported")
_BASES = ("unknown", "page", "participant", "flag", "explicit")


def _merge_value(left, right):
    if left == right:
        return left
    if left == "conflict" or right == "conflict":
        return "conflict"
    if left in _STATES:
        if right in _STATES and _STATES.index(left) > _STATES.index(right):
            return left
        return right
    return left if right in _STATES else "conflict"


def _merge_json(previous: str, incoming: str) -> str:
    """Commutative, idempotent join of two validated observations."""
    old, new = json.loads(previous), json.loads(incoming)
    old["sources"] = sorted(set(old["sources"]).union(new["sources"]))
    old["basis"] = max(old["basis"], new["basis"], key=_BASES.index)
    for key in ("media_count", "is_from_queue", "changed_at"):
        old[key] = _merge_value(old[key], new[key])
    # Keep target IDs distinct from state words even when an ID spells "null".
    a, b = old["reply"], new["reply"]
    link = _merge_value(a if len(a) == 2 else a[0], b if len(b) == 2 else b[0])
    old["reply"] = link if isinstance(link, list) else [link]
    return json.dumps(old, separators=(",", ":"), sort_keys=True)


_UPSERT = """
    ON CONFLICT(creator_account_id,message_id) DO UPDATE SET
        observation_json=merge_observation(observation_json,excluded.observation_json),
        recorded_at=excluded.recorded_at
    WHERE observation_json<>excluded.observation_json
      AND observation_json<>merge_observation(observation_json,excluded.observation_json)
"""


def observe_message(connection, key, event_id, message, now):
    if "observation" not in message:
        return
    # A redacted event has no scope references. Even a subsequent independent
    # creator import with the same ID cannot inherit that stale enrichment.
    connection.create_function("merge_observation", 2, _merge_json, deterministic=True)
    connection.execute(
        """INSERT INTO message_observations(creator_account_id,message_id,observation_json,recorded_at)
           SELECT m.creator_account_id,m.message_id,?,?
             FROM raw_event_references r
             JOIN account_messages m ON m.creator_account_id=r.creator_account_id
                  AND m.message_id=r.scope_key AND m.chat_id=? AND m.is_deleted=0
            WHERE r.creator_account_id=? AND r.agent_installation_id=? AND r.agent_stream_id=?
              AND r.event_id=? AND r.scope_kind='message' AND r.scope_key=?
              AND NOT EXISTS (
                  SELECT 1 FROM entity_tombstones
                   WHERE creator_account_id=m.creator_account_id AND entity_kind='message' AND entity_id=m.message_id
              )""" + _UPSERT,
        (json.dumps(message["observation"], separators=(",", ":"), sort_keys=True), now,
         message["chat_id"], *key.sql(), event_id, message["message_id"]),
    )


def observe_snapshot(connection, scope, now):
    """Record enrichments even if no canonical content changed on this snapshot."""
    # Older stores can replay their pre-upgrade snapshots. Do not acknowledge
    # new evidence on a schema that cannot retain it.
    if connection.execute("PRAGMA user_version").fetchone()[0] < 36:
        if connection.execute(
            """SELECT 1 FROM snapshot_message_records
               WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=? AND snapshot_id=?
                 AND json_type(record_json,'$.message.observation')='object' LIMIT 1""", scope,
        ).fetchone():
            raise ValueError("message observations require canonical schema 36")
        return
    connection.create_function("merge_observation", 2, _merge_json, deterministic=True)
    connection.execute(
        """INSERT INTO message_observations(creator_account_id,message_id,observation_json,recorded_at)
           SELECT s.creator_account_id,s.message_id,json_extract(s.record_json,'$.message.observation'),?
             FROM snapshot_message_records s
             JOIN account_messages m ON m.creator_account_id=s.creator_account_id
                  AND m.message_id=s.message_id AND m.chat_id=s.chat_id AND m.is_deleted=0
            WHERE s.creator_account_id=? AND s.agent_installation_id=?
              AND s.agent_stream_id=? AND s.snapshot_id=? AND s.is_tombstone=0
              AND json_type(s.record_json,'$.message.observation')='object'
              AND NOT EXISTS (
                  SELECT 1 FROM entity_tombstones
                   WHERE creator_account_id=s.creator_account_id AND entity_kind='message' AND entity_id=s.message_id
              )""" + _UPSERT,
        (now, *scope),
    )
