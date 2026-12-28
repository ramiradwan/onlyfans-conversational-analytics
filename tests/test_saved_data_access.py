"""OFF-04. Prove the saved-data authority cannot mint a full-runtime session."""
from datetime import timedelta
from functools import partial

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.endpoints import saved_data, text_analysis_preview, webauthn
from app.api.security import get_runtime_policy
from app.persistence.auth import RevocationKey, RevocationScopeType, SQLiteAuthenticationStore
from app.persistence.retention import CreatorVaultRetention
from app.security.saved_data import SavedDataSessions
from app.security.webauthn import WebAuthnAuthorityPort, WebAuthnService
from app.startup_state import StartupStates
from tests.kept_connections import connections_kept
from test_creator_vault_export import database, seed_message
import test_creator_vault_export as vault_fixture
from test_webauthn_routes import (
    ACCOUNT_ID, CREDENTIAL_ID, INSTANT, ORIGIN, RP_ID, _authentication_payload,
    _register_public_key, _seeded_store,
)

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    location = tmp_path / "auth.sqlite3"
    _seeded_store(location, INSTANT)
    clock = [INSTANT]
    store = SQLiteAuthenticationStore(location, clock=lambda: clock[0])
    key = ec.generate_private_key(ec.SECP256R1())
    _register_public_key(store, key)
    service = WebAuthnService(store, relying_party_id=RP_ID, expected_origin=ORIGIN, relying_party_name="Dipsy",
        challenge_ttl_seconds=60, session_ttl_seconds=120, clock=lambda: clock[0])
    port = WebAuthnAuthorityPort(store, clock=lambda: clock[0])
    app = FastAPI()
    app.state.startup_states = StartupStates(lambda: None)
    app.include_router(saved_data.router)
    app.include_router(webauthn.router)
    app.include_router(text_analysis_preview.router)
    app.dependency_overrides[saved_data.require_local_installation] = lambda: None
    app.dependency_overrides[webauthn.require_activated_runtime] = lambda: None
    app.dependency_overrides[webauthn.authentication_store] = lambda: store
    app.dependency_overrides[webauthn.webauthn_service] = lambda: service
    app.dependency_overrides[webauthn.webauthn_authority_port] = lambda: port
    app.dependency_overrides[get_runtime_policy] = lambda: store.build_runtime_policy()
    monkeypatch.setattr(saved_data, "_sessions", SavedDataSessions())
    db = database(tmp_path / "canonical.sqlite3")
    monkeypatch.setattr(saved_data.transport_manager, "canonical_database", db)
    monkeypatch.setattr(vault_fixture, "ACCOUNT", ACCOUNT_ID)
    seed_message(db, text="OFF-04 synthetic archive item")
    seed_message(db, message_id="message-2", text="OFF-04 neighboring item")
    monkeypatch.setattr(saved_data.creator_vault, "_retention",
                        lambda: CreatorVaultRetention(db, clock=lambda: clock[0]))
    CreatorVaultRetention(db, clock=lambda: vault_fixture.NOW).set_policy(
        ACCOUNT_ID, "finite", finite_horizon_days=365, creator_action_ref="fixture-owner")
    with TestClient(app, base_url=ORIGIN.replace("http:", "https:"), headers={"Origin": ORIGIN}) as client:
        assert client.post(saved_data.PREFIX + "/available").json() == {"available": False}
        challenge = client.post("/api/v1/webauthn/login/begin").json()["challenge"]
        result = client.post("/api/v1/webauthn/login/finish", json=_authentication_payload(key, challenge))
        assert result.status_code == 200
        client.cookies.clear()
        yield client, store, key, clock


def test_saved_owner_can_view_export_delete_beyond_grace(workspace, monkeypatch):
    client, store, key, clock = workspace
    assert client.post(saved_data.PREFIX + "/available").json() == {"available": True}
    clock[0] += timedelta(days=30)
    api = saved_data.PREFIX
    assert client.post("/api/v1/webauthn/login/begin").status_code == 403
    assert client.post(api + "/available").json() == {"available": True, "authorization_expired": True}
    assert client.post(api + "/view").status_code == 403
    options = client.post(api + "/login/begin").json()
    assert options["userVerification"] == "required"
    assert options["allowCredentials"] == [{"type": "public-key", "id": CREDENTIAL_ID}]
    assertion = _authentication_payload(key, options["challenge"], counter=2)
    signed = client.post(api + "/login/finish", json=assertion)
    assert signed.status_code == 200
    csrf = {"x-csrf-token": signed.json()["csrf_token"]}
    assert client.post(api + "/login/finish", json=assertion).status_code == 403
    assert client.post(api + "/delete").status_code == 403
    assert store.read_bridge_session(client.cookies.get(saved_data.COOKIE)) is None
    assert webauthn.settings.bridge_session_cookie_name not in client.cookies
    assert client.post("/api/v1/webauthn/login/begin", headers=csrf).status_code == 403
    prepare = {"external_key": "51b95f39-20aa-4373-ad82-52d00c377818", "expected_profile_sha256": "0" * 64}
    assert client.post("/api/v1/nlp/previews", headers=csrf, json=prepare).status_code == 401
    original, neighbor = client.post(api + "/view", headers=csrf).json()["messages"]
    assert original["text"] == "OFF-04 synthetic archive item"
    assert set(original) == set(neighbor) == {"id", "text", "sent_at"}
    with saved_data.transport_manager.canonical_database.transaction() as db:
        db.execute("""INSERT INTO entity_conflicts(creator_account_id,entity_kind,entity_id,reason,
            existing_hash,incoming_hash,stream_epoch,source_seq,observed_at)
            VALUES (?,'message',?,'stored_version_kept','first','other',1,2,?)""",
            (ACCOUNT_ID, original["id"], clock[0].isoformat()))
    assert client.post(api + "/view", headers=csrf).json()["messages"] == [
        {**original, "stored_version_kept": True}, neighbor]
    export = client.post(api + "/export", headers=csrf)
    assert "attachment" in export.headers["content-disposition"]
    assert export.json()["messages"][0]["text"] == "OFF-04 synthetic archive item"
    assert "stored_version_kept" not in export.json()["messages"][0]
    assert client.post(api + "/delete", headers=csrf).status_code == 200
    assert client.post(api + "/export", headers=csrf).json()["messages"] == []
    monkeypatch.setattr(saved_data, "_sessions", SavedDataSessions())
    assert client.post(api + "/view", headers=csrf).status_code == 403
    challenge = client.post(api + "/login/begin").json()["challenge"]
    signed = client.post(api + "/login/finish", json=_authentication_payload(key, challenge, counter=3))
    csrf = {"x-csrf-token": signed.json()["csrf_token"]}
    assert client.post(api + "/view", headers=csrf).json()["messages"] == []
    store.revoke(RevocationKey(RevocationScopeType.WEBAUTHN_CREDENTIAL, CREDENTIAL_ID), reason="owner removed passkey")
    assert client.post(api + "/export", headers=csrf).status_code == 403
    assert client.post(api + "/login/begin").status_code == 403


def test_export_uses_the_retention_clock(workspace, monkeypatch):
    client, _, key, clock = workspace
    monkeypatch.setattr(saved_data, "CreatorVaultExporter", partial(
        saved_data.CreatorVaultExporter, clock=lambda: clock[0] + timedelta(days=400),
    ))
    api = saved_data.PREFIX
    challenge = client.post(api + "/login/begin").json()["challenge"]
    signed = client.post(api + "/login/finish", json=_authentication_payload(key, challenge, counter=2))
    assert signed.status_code == 200
    csrf = {"x-csrf-token": signed.json()["csrf_token"]}

    export = client.post(api + "/export", headers=csrf)
    assert export.status_code == 200
    assert len(export.json()["messages"]) == 2
    assert export.json()["manifest"]["generated_at"] == clock[0].isoformat()


def test_challenges_are_bound_to_their_purpose_and_original_key(workspace):
    client, _, key, _ = workspace
    api = saved_data.PREFIX
    normal = client.post("/api/v1/webauthn/login/begin").json()["challenge"]
    saved = client.post(api + "/login/begin").json()["challenge"]
    assert client.post(api + "/login/finish", json=_authentication_payload(key, normal, counter=2)).status_code == 403
    wrong = _authentication_payload(ec.generate_private_key(ec.SECP256R1()), saved, counter=2)
    assert client.post(api + "/login/finish", json=wrong).status_code == 403
    assert client.post(api + "/view").status_code == 403
    result = client.post("/api/v1/webauthn/login/finish", json=_authentication_payload(key, saved, counter=2))
    assert result.status_code == 400
    assert not client.cookies


def test_one_message_deletion_preserves_neighbor_and_checks_origin(workspace, monkeypatch):
    client, _, key, clock = workspace
    clock[0] += timedelta(days=30)
    from app.api import security
    monkeypatch.setattr(security, "_development_context_allowed", lambda: False)
    monkeypatch.setattr(security.settings, "bridge_origin", ORIGIN)
    api = saved_data.PREFIX
    # Abandoning the Windows ceremony leaves every data operation locked.
    assert client.post(api + "/login/begin").status_code == 200
    assert client.post(api + "/export").status_code == 403
    assert client.post(api + "/metrics").status_code == 403
    options = client.post(api + "/login/begin").json()
    response = client.post(api + "/login/finish", json=_authentication_payload(key, options["challenge"], counter=2))
    assert response.status_code == 200
    csrf = {"x-csrf-token": response.json()["csrf_token"]}
    from app.services import insights_service
    seen = []
    def stored_metrics(account_id):
        seen.append(account_id)
        return {"creator_metrics": {"message_count": 2}}
    monkeypatch.setattr(insights_service, "saved_metrics", stored_metrics)
    assert client.post(api + "/metrics", headers={**csrf, "Origin": "https://different.example"}).status_code == 403
    assert client.post(api + "/metrics", headers=csrf).json() == {"creator_metrics": {"message_count": 2}}
    assert seen == [ACCOUNT_ID]
    from threading import get_ident

    loop_thread = client.portal.call(get_ident)
    delete_message = CreatorVaultRetention.delete_message

    def delete_off_loop(*args, **kwargs):
        assert get_ident() != loop_thread
        return delete_message(*args, **kwargs)

    monkeypatch.setattr(CreatorVaultRetention, "delete_message", delete_off_loop)
    projected = []

    async def project_committed_state(account):
        projected.append(account)

    monkeypatch.setattr(saved_data.creator_vault.transport_manager, "project_committed_state", project_committed_state)
    target = api + "/messages/delete"
    body = {"message_id": "message-1"}
    assert client.post(target, headers={**csrf, "Origin": "https://different.example"}, json=body).status_code == 403
    assert client.post(target, headers=csrf, json={"message_id": ""}).status_code == 422
    assert client.post(target, headers=csrf).status_code == 422
    deletion = client.post(target, headers=csrf, json=body)
    assert deletion.status_code == 200
    assert deletion.json() == {"deleted": True}
    assert projected == [ACCOUNT_ID]
    assert client.post(target, headers=csrf, json=body).status_code == 404
    assert [m["text"] for m in client.post(api + "/export", headers=csrf).json()["messages"]] == [
        "OFF-04 neighboring item"]
    assert client.post(api + "/lock", headers=csrf).json() == {"locked": True}
    assert client.post(api + "/view", headers=csrf).status_code == 403


@pytest.mark.parametrize("archived,hidden", [(False, False), (False, True), (True, True)])
def test_offline_owner_can_delete_by_id_without_reading_or_exporting_text(workspace, monkeypatch, archived, hidden):
    client, _, key, clock = workspace
    api = saved_data.PREFIX
    retention = saved_data.creator_vault._retention()
    if not archived:
        retention.set_policy(ACCOUNT_ID, "disabled", creator_action_ref="fixture-off")
    retention.unlink(ACCOUNT_ID, preserve_archive=True)
    if hidden:
        # A previous installation marked this message before erasure was automatic.
        with retention.database.transaction() as db:
            db.execute("UPDATE account_messages SET is_deleted=1 WHERE message_id='message-1'")
    monkeypatch.setattr(vault_fixture, "ACCOUNT", "other-owner")
    seed_message(retention.database, message_id="other-message")
    clock[0] += timedelta(days=30)
    assert client.post("/api/v1/webauthn/login/begin").status_code == 403
    challenge = client.post(api + "/login/begin").json()["challenge"]
    signed = client.post(api + "/login/finish", json=_authentication_payload(key, challenge, counter=2))
    csrf = {"x-csrf-token": signed.json()["csrf_token"]}

    target, neighbor = client.post(api + "/view", headers=csrf).json()["messages"]
    assert target == {"id": "message-1", "sent_at": (vault_fixture.NOW - timedelta(days=2)).isoformat(), "text": None}
    assert neighbor["id"] == "message-2"
    assert neighbor["text"] == ("OFF-04 neighboring item" if archived else None)
    assert client.post(api + "/view", json={"after": target["id"]}, headers=csrf).json()["messages"] == [neighbor]
    exported = client.post(api + "/export", headers=csrf).json()["messages"]
    assert [m["message_id"] for m in exported] == (["message-2"] if archived else [])
    delete = api + "/messages/delete"
    assert client.post(delete, json={"message_id": "other-message"}, headers=csrf).status_code == 404
    assert client.post(delete, json={"message_id": target["id"]}, headers=csrf).json() == {"deleted": True}
    assert client.post(api + "/view", headers=csrf).json()["messages"] == [neighbor]
    with retention.database.read() as db:
        assert {row[0] for row in db.execute("SELECT message_id FROM account_messages")} == {"message-2", "other-message"}


def test_long_message_id_can_end_a_page_and_be_deleted_offline(workspace):
    client, _, key, _ = workspace
    api = saved_data.PREFIX
    retention = saved_data.creator_vault._retention()
    retention.set_policy(ACCOUNT_ID, "disabled", creator_action_ref="fixture-off")
    # 48 earlier IDs and message-1 put the long ID just before message-2.
    long_id = "message-1" + "7" * 8192
    with connections_kept():
        for i in range(48):
            seed_message(retention.database, message_id=f"earlier-{i}")
        seed_message(retention.database, message_id=long_id)
    challenge = client.post(api + "/login/begin").json()["challenge"]
    signed = client.post(api + "/login/finish", json=_authentication_payload(key, challenge, counter=2))
    csrf = {"x-csrf-token": signed.json()["csrf_token"]}

    first = client.post(api + "/view", headers=csrf).json()
    assert first["next"] == first["messages"][-1]["id"] == long_id
    last = client.post(api + "/view", headers=csrf, json={"after": first["next"]}).json()
    assert [row["id"] for row in last["messages"]] == ["message-2"]
    assert last["next"] is None
    deleted = client.post(api + "/messages/delete", headers=csrf, json={"message_id": long_id})
    assert deleted.json() == {"deleted": True}
    remaining = client.post(api + "/view", headers=csrf).json()
    assert remaining["next"] is None
    assert [row["id"] for row in remaining["messages"][-2:]] == ["message-1", "message-2"]


def test_reading_never_extends_saved_session(workspace, monkeypatch):
    client, _, key, _ = workspace
    now = [0]
    monkeypatch.setattr(saved_data, "_sessions", SavedDataSessions(clock=lambda: now[0]))
    api = saved_data.PREFIX
    challenge = client.post(api + "/login/begin").json()["challenge"]
    issued = client.post(api + "/login/finish", json=_authentication_payload(key, challenge, counter=2)).json()
    csrf = {"x-csrf-token": issued["csrf_token"]}
    now[0] = issued["expires_in"] - 1
    assert client.post(api + "/view", headers=csrf).status_code == 200
    now[0] += 1
    assert client.post(api + "/view", headers=csrf).status_code == 403


@pytest.mark.parametrize("change", ["new_key", "withdrawn_owner", "operator", "account_removed"])
def test_changed_local_owner_is_denied(workspace, change):
    client, store, _, clock = workspace
    clock[0] += timedelta(days=30)
    with store.database.transaction() as connection:
        if change == "new_key":
            connection.execute("UPDATE installation_key_reference SET installation_key_jkt='new'")
        elif change == "withdrawn_owner":
            connection.execute("UPDATE verified_grant_references SET revoked_at=expires_at WHERE grant_type='membership_snapshot'")
        elif change == "operator":
            connection.execute("""UPDATE verified_grant_references SET membership_roles='["creator_operator"]'
                                  WHERE grant_type='membership_snapshot'""")
        else:
            connection.execute("""UPDATE verified_grant_references SET allowed_creator_account_ids='[]'
                                  WHERE grant_type='membership_snapshot'""")
    assert client.post(saved_data.PREFIX + "/available").json() == {"available": False}
    assert client.post(saved_data.PREFIX + "/login/begin").status_code == 403

def test_only_the_open_archive_session_follows_committed_removals(workspace):
    from types import SimpleNamespace
    client, store, key, clock = workspace
    clock[0] += timedelta(days=30)
    api = saved_data.PREFIX
    options = client.post(api + "/login/begin").json()
    issued = client.post(api + "/login/finish", json=_authentication_payload(key, options["challenge"], counter=2))
    assert issued.status_code == 200
    request = SimpleNamespace(app=client.app, cookies=client.cookies)
    watcher = saved_data.saved_session_events(request, store)
    before = watcher.read()
    assert before[0] == "available"
    db = saved_data.transport_manager.canonical_database
    with pytest.raises(RuntimeError):
        with db.transaction() as connection:
            connection.execute("UPDATE account_heads SET canonical_revision=canonical_revision+1")
            raise RuntimeError
    assert watcher.read() == before
    assert client.post(api + "/messages/delete", json={"message_id": "message-1"},
                       headers={"x-csrf-token": issued.json()["csrf_token"]}).status_code == 200
    assert watcher.read() != before
    assert watcher.read()[0] == "available"
    client.post(api + "/lock")
    assert watcher.read()[0] == "locked"
