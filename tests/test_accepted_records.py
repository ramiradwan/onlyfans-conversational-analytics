"""What the extension has accepted, the app stores: the extension's own list of edge records, through the app's entry."""
import json
from pathlib import Path
import subprocess

import pytest

from app.persistence.factory import create_canonical_repositories
from app.protocol import AGENT_TO_BRAIN_ADAPTER
from app.transport.companion_records import Assembly, encode_document
from tests import test_history_v2 as frames

pytestmark = [pytest.mark.ci_tier("integration")]

EXTENSION = """
import { channelRecords, sendRecords } from './extension/tests/accepted-records.mjs';
const { frames } = await sendRecords(process.argv[1]);
for (const frame of frames) console.log(JSON.stringify(channelRecords(frame, JSON.parse(process.argv[2]))));
"""


def received(records):
    """One frame as the encrypted channel hands it to the app."""
    assembly = Assembly()
    *_, document = [assembly.feed(record.encode()) for record in records]
    return AGENT_TO_BRAIN_ADAPTER.validate_json(encode_document(document)).payload


@pytest.mark.parametrize("way", ["page", "signer"])
def test_the_app_stores_every_record_that_the_extension_accepts(tmp_path, way):
    sent = subprocess.run(["node", "--input-type=module", "-e", EXTENSION, way, json.dumps(frames.identity())],
                          capture_output=True, text=True, encoding="utf-8", check=True,
                          cwd=Path(__file__).resolve().parents[1]).stdout.splitlines()
    repositories = create_canonical_repositories("sqlite", canonical_path=tmp_path / "canonical.db")
    history, key = repositories.history, frames.StreamKey(frames.ACCOUNT_ID, frames.INSTALLATION_ID, frames.STREAM_ID)
    frames.authorize_history(history, consent_revision="synthetic-consent-v1", authorized_platform_creator_id="9001")
    snapshot = dict(begin=history.begin_snapshot, chunk=history.add_snapshot_chunk, commit=history.commit_snapshot)
    chats, messages = set(), set()
    for payload in map(received, map(json.loads, sent)):
        save = history.commit_delta if hasattr(payload, "change") else snapshot[payload.frame_kind]
        assert save(key, payload).status == "accepted"
        change = getattr(payload, "change", None)
        if getattr(change, "type", None) == "chat.upsert":
            chats.add(change.chat.chat_id)
        if getattr(change, "type", None) == "message.upsert":
            messages.add((change.message.message_id, change.message.text))
    with repositories.database.read() as connection:
        assert chats == {row[0] for row in connection.execute("SELECT chat_id FROM account_chats")} != set()
        assert messages == {tuple(row) for row in connection.execute("SELECT message_id,text FROM account_messages")} != set()
