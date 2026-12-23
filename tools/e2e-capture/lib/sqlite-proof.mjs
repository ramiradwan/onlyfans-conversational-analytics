import { execFile } from 'node:child_process';
import { promisify } from 'node:util';

import { PRODUCT_ROOT, pythonExecutable } from './paths.mjs';

const execFileAsync = promisify(execFile);

export const OPEN_STORE_SCRIPT = String.raw`
def open_store(filename, scope):
    key = database_key(filename, scope)
    # Even a read-only open can create shared memory for a closed WAL database.
    if sys.platform == "win32":
        create_private_windows_wal_files(Path(filename))
    connection = open_encrypted_sqlite(filename, key, read_only=True)
    if sys.platform == "win32":
        try:
            # The last writer may have removed the precreated files. Initialize
            # the WAL and secure the files SQLite now holds before reading proof.
            connection.execute("SELECT COUNT(*) FROM sqlite_schema").fetchone()
            for suffix in ("-wal", "-shm"):
                private_file_identity(Path(f"{filename}{suffix}"), missing_ok=True)
        except BaseException:
            connection.close()
            raise
    return connection
`;

// The stores are SQLCipher databases, so the proof opens them through the
// product's own keyed boundary. Scopes come from the runtime definitions so
// this reader cannot drift from the code that wrote the files.
const PROOF_SCRIPT = String.raw`
import json
import sys
from pathlib import Path

from app.persistence.database import (
    PROJECTION_KEY_SCOPE,
    CanonicalSQLite,
    open_encrypted_sqlite,
)
from app.persistence.private_files import create_private_windows_wal_files, private_file_identity
from app.security.local_data_key import database_key

def change_type(raw_event):
    document = json.loads(raw_event)
    change = document.get("change")
    return change.get("type") if isinstance(change, dict) else document.get("type")

def count_slot_rows(connection, table, slots):
    return sum(
        connection.execute(
            f"SELECT COUNT(*) FROM {table} "
            "WHERE creator_account_id=? AND projection_slot=?",
            (row[0], row[1]),
        ).fetchone()[0]
        for row in slots
    )

def slot_document(row):
    return {
        "creatorAccountId": row[0],
        "projectionSlot": row[1],
        "generationId": row[2],
        "projectedCanonicalRevision": row[3],
        "readRevision": row[4],
    }

${OPEN_STORE_SCRIPT}
canonical = open_store(sys.argv[1], CanonicalSQLite.store_name)
projection = open_store(sys.argv[2], PROJECTION_KEY_SCOPE)
try:
    event_rows = canonical.execute(
        "SELECT event_id, source_seq, event_json FROM raw_ingest_events ORDER BY source_seq"
    ).fetchall()
    event = canonical.execute(
        "SELECT COUNT(*), COUNT(DISTINCT source_seq), MIN(source_seq), MAX(source_seq) "
        "FROM raw_ingest_events"
    ).fetchone()
    checkpoint = canonical.execute(
        "SELECT COUNT(*), COALESCE(MAX(committed_source_seq), 0) FROM ingest_checkpoints"
    ).fetchone()
    view_revision = canonical.execute(
        "SELECT COALESCE(MAX(view_revision), 0) FROM account_heads"
    ).fetchone()[0]
    activations = canonical.execute(
        """SELECT h.creator_account_id,i.generation_id,i.activated_view_revision
             FROM account_heads h
             JOIN projection_activation_intents i
               ON i.creator_account_id=h.creator_account_id
              AND i.state='activated'
              AND i.activated_view_revision=h.view_revision
            WHERE i.target_canonical_revision=(
                      SELECT MAX(i2.target_canonical_revision)
                        FROM projection_activation_intents i2
                       WHERE i2.creator_account_id=i.creator_account_id
                         AND i2.state='activated'
                         AND i2.activated_view_revision=h.view_revision
                  )
            ORDER BY h.creator_account_id"""
    ).fetchall()
    projection_accounts = projection.execute(
        """SELECT creator_account_id,projection_slot,generation_id,
                  projected_revision,read_revision
             FROM projection_accounts
            ORDER BY creator_account_id,projection_slot"""
    ).fetchall()
    active_slots = []
    for account_id, generation_id, activated_view_revision in activations:
        matches = [
            row for row in projection_accounts
            if row[0] == account_id and row[2] == generation_id
        ]
        if len(matches) != 1:
            raise RuntimeError(
                f"canonical activation {account_id}/{generation_id} resolved to "
                f"{len(matches)} projection slots"
            )
        if matches[0][4] != activated_view_revision:
            raise RuntimeError(
                f"canonical activation {account_id}/{generation_id} read revision mismatch"
            )
        active_slots.append(matches[0])
    active_keys = {(row[0], row[1]) for row in active_slots}
    inactive_slots = [
        row for row in projection_accounts if (row[0], row[1]) not in active_keys
    ]
    slot_counts = projection.execute(
        """SELECT creator_account_id,COUNT(*)
             FROM projection_accounts
            GROUP BY creator_account_id
            ORDER BY creator_account_id"""
    ).fetchall()
    projected_read_revision = max((row[4] for row in active_slots), default=0)
    projected_canonical_revision = max((row[3] for row in active_slots), default=0)
    result = {
        "streamCount": checkpoint[0],
        "committedSourceSeq": checkpoint[1],
        "eventCount": event[0],
        "distinctEventSequenceCount": event[1],
        "minimumEventSequence": event[2],
        "maximumEventSequence": event[3],
        "canonicalChatCount": canonical.execute(
            "SELECT COUNT(*) FROM account_chats WHERE is_deleted=0"
        ).fetchone()[0],
        "canonicalMessageCount": canonical.execute(
            "SELECT COUNT(*) FROM account_messages WHERE is_deleted=0"
        ).fetchone()[0],
        "indexedChatCount": sum(projection.execute(
            "SELECT total FROM inbox_counts WHERE account=? AND slot=?", (row[0], row[1])
        ).fetchone()[0] for row in active_slots),
        "readModelChatCount": count_slot_rows(
            projection, "conversation_summaries", active_slots
        ),
        "readModelMessageCount": count_slot_rows(
            projection, "projection_messages", active_slots
        ),
        "inactiveReadModelChatCount": count_slot_rows(
            projection, "conversation_summaries", inactive_slots
        ),
        "inactiveReadModelMessageCount": count_slot_rows(
            projection, "projection_messages", inactive_slots
        ),
        "projectionSlotCount": len(projection_accounts),
        "maximumProjectionSlotsPerAccount": max(
            (row[1] for row in slot_counts), default=0
        ),
        "projectionSlotCountsByAccount": [
            {"creatorAccountId": row[0], "slotCount": row[1]}
            for row in slot_counts
        ],
        "activeProjectionSlots": [slot_document(row) for row in active_slots],
        "inactiveProjectionSlots": [slot_document(row) for row in inactive_slots],
        "viewRevision": view_revision,
        "projectionReadRevision": projected_read_revision,
        "projectedCanonicalRevision": projected_canonical_revision,
        "canonicalAccountIds": [row[0] for row in canonical.execute(
            "SELECT DISTINCT creator_account_id FROM account_chats ORDER BY creator_account_id"
        )],
        "projectionAccountIds": [row[0] for row in projection.execute(
            "SELECT DISTINCT creator_account_id FROM projection_accounts ORDER BY creator_account_id"
        )],
        "eventIds": [row[0] for row in event_rows],
        "eventSequences": [row[1] for row in event_rows],
        "eventChangeTypes": [change_type(row[2]) for row in event_rows],
    }
    result["eventSequenceIsContiguous"] = (
        event[0] == 0
        or (
            event[0] == event[1]
            and event[3] - event[2] + 1 == event[0]
        )
    )
    print(json.dumps(result, separators=(",", ":")))
finally:
    projection.close()
    canonical.close()
`;

export async function readSqliteProof({ canonicalDatabasePath, projectionDatabasePath }) {
  const { stdout } = await execFileAsync(
    pythonExecutable(),
    ['-c', PROOF_SCRIPT, canonicalDatabasePath, projectionDatabasePath],
    {
      cwd: PRODUCT_ROOT,
      // Must match BrainProcess, or the two sides derive different keys.
      env: { ...process.env, ENVIRONMENT: 'test' },
      windowsHide: true,
      maxBuffer: 64 * 1024,
    },
  );
  return JSON.parse(stdout);
}
