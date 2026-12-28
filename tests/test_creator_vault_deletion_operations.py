from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.api.security import AuthContext, csrf_token, get_runtime_policy
from app.bootstrap import transport_manager
from app.main import app
from app.security.runtime_policy import AuthorizationEpoch, RuntimePolicy
from app.transport.manager import DEV_ACCOUNT_ID, DEV_PRINCIPAL_ID

pytestmark = [pytest.mark.ci_tier('integration')]

# The routes read the system clock, so the seeded history is dated from it.
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def policy() -> RuntimePolicy:
    return RuntimePolicy(
        identity=AuthContext(
            DEV_PRINCIPAL_ID,
            DEV_ACCOUNT_ID,
            "creator",
            "dev-platform-creator",
            "deletion-operation-session",
        ),
        authorization_epoch=AuthorizationEpoch(0),
    )


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", raising=False)
    transport_manager.reset()
    with transport_manager.canonical_database.transaction() as connection:
        connection.execute("DELETE FROM managed_deletion_operations")
        connection.execute("DELETE FROM archive_membership")
        connection.execute("DELETE FROM participant_deletion_chat_scopes")
        connection.execute("DELETE FROM deletion_barriers")
        # Barrier revisions restart from one, so the derived work's completed revision goes too.
        connection.execute("DELETE FROM derived_deletion_work")
        connection.execute("DELETE FROM archive_policies")
    app.dependency_overrides.clear()
    app.dependency_overrides[get_runtime_policy] = policy
    yield
    app.dependency_overrides.clear()
    transport_manager.reset()
    with transport_manager.canonical_database.transaction() as connection:
        connection.execute("DELETE FROM managed_deletion_operations")
        connection.execute("DELETE FROM archive_membership")
        connection.execute("DELETE FROM participant_deletion_chat_scopes")
        connection.execute("DELETE FROM deletion_barriers")
        connection.execute("DELETE FROM derived_deletion_work")
        connection.execute("DELETE FROM archive_policies")


def seed_message() -> None:
    now = NOW.isoformat()
    with transport_manager.canonical_database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO account_heads(creator_account_id,updated_at) VALUES (?,?)",
            (DEV_ACCOUNT_ID, now),
        )
        connection.execute(
            """INSERT OR IGNORE INTO account_chats(
                   creator_account_id,chat_id,record_kind,platform_user_id,display_name,
                   upstream_updated_at,content_hash,winning_stream_epoch,winning_source_seq,
                   winning_event_id,is_deleted,updated_at,lifecycle_origin,lifecycle_started_at)
               VALUES (?,'chat-1','full','participant-1','Participant',?,'chat-hash',
                       1,1,'chat-event',0,?,'ordinary',?)""",
            (DEV_ACCOUNT_ID, now, now, now),
        )
        connection.execute(
            """INSERT OR IGNORE INTO account_messages(
                   creator_account_id,message_id,chat_id,sender_platform_user_id,text,sent_at,
                   direction,upstream_updated_at,content_hash,winning_stream_epoch,
                   winning_source_seq,winning_event_id,is_deleted,updated_at,
                   lifecycle_origin,lifecycle_started_at)
               VALUES (?,'message-1','chat-1','participant-1','private text',?,'inbound',
                       NULL,'message-hash',1,1,'message-event',0,?,'ordinary',?)""",
            (DEV_ACCOUNT_ID, now, now, now),
        )


def message_exists() -> bool:
    with transport_manager.canonical_database.read() as connection:
        return connection.execute(
            "SELECT 1 FROM account_messages WHERE creator_account_id=? AND message_id='message-1'",
            (DEV_ACCOUNT_ID,),
        ).fetchone() is not None


@pytest.mark.asyncio
async def test_startup_erasure_admits_every_pending_account_once():
    from app.analytics.opaque_refs import account_ref
    from app.persistence.deletion_operations import ManagedDeletionOperations
    from app.persistence.retention import CreatorVaultRetention
    from app.services.derived_deletion import DerivedDeletionService

    database = transport_manager.canonical_database
    account_ids = [f"startup-account-{number}" for number in range(6)]
    for account_id in account_ids:
        CreatorVaultRetention(database).delete_message(account_id, "synthetic-message")

    operations = ManagedDeletionOperations(database)
    attempts = dict.fromkeys(account_ids, 0)

    async def project(account_id):
        pass

    def erase(account_id, revision, **kwargs):
        attempts[account_id] += 1
        if account_id == account_ids[0]:
            if attempts[account_id] <= 3:
                return None
            if attempts[account_id] <= 5:
                raise ValueError("nlp_findings_deadline")
        return {
            "account_ref": account_ref(account_id),
            "target_revision": revision,
            "account_revision": revision,
            "deletion_evidence": operations.evidence(account_id, revision),
            "store_identity": "synthetic-store",
        }

    service = DerivedDeletionService(
        operations, project_committed=project, reconcile_findings=erase, max_steps=2,
    )
    await service.run_pending(startup_cancel=lambda: False)
    assert 0 < attempts[account_ids[0]] <= 2, "one startup account exhausted the whole pass"
    assert operations.fenced_accounts() == {account_ids[0]}
    for _ in range(6):
        await service.run_pending(startup_cancel=lambda: False)
        if not operations.fenced_accounts():
            break
    assert not operations.fenced_accounts(), "startup erasure did not complete every account"


@pytest.mark.asyncio
async def test_periodic_erasure_revisits_incomplete_startup_work(monkeypatch, tmp_path):
    from app import bootstrap
    from app.analytics import runtime
    from app.analytics.opaque_refs import account_ref
    from app.persistence.deletion_operations import ManagedDeletionOperations
    from app.persistence.factory import open_canonical_history
    from app.persistence.retention import CreatorVaultRetention
    from app.services.derived_deletion import DerivedDeletionService
    from app.services import retention_maintenance

    database = open_canonical_history(tmp_path / "periodic.sqlite3").database
    account_ids = ["busy", "other"]
    for account_id in account_ids:
        CreatorVaultRetention(database).delete_message(account_id, "synthetic-message")
    operations = ManagedDeletionOperations(database)

    async def project(account_id):
        pass

    def erase(account_id, revision, **kwargs):
        # Neither the passes of the start nor the one that follows them at once can finish it.
        if account_id == "busy" and len(passes) <= retention_maintenance.STARTUP_DELETION_PASSES:
            raise ValueError("nlp_erasure_source_changed")
        return {
            "account_ref": account_ref(account_id), "target_revision": revision,
            "deletion_evidence": operations.evidence(account_id, revision),
            "account_revision": revision, "store_identity": "synthetic-store",
        }

    from types import SimpleNamespace

    monkeypatch.setattr(bootstrap, "transport_manager", SimpleNamespace(
        canonical_database=database, project_committed_state=project,
    ))
    monkeypatch.setattr(runtime, "reconcile_findings_erasure", erase)
    monkeypatch.setattr(retention_maintenance, "DEFAULT_MAINTENANCE_INTERVAL_SECONDS", .05)
    passes, periodic_pass = [], asyncio.Event()
    run_pending = DerivedDeletionService.run_pending

    async def observe_pass(service, *, startup_cancel=None):
        passes.append(await run_pending(service, startup_cancel=startup_cancel))
        if passes[-1]:
            periodic_pass.set()
        return passes[-1]

    monkeypatch.setattr(DerivedDeletionService, "run_pending", observe_pass)
    stopped = asyncio.Event()
    await retention_maintenance.start_default_retention_maintenance(startup_cancel=stopped.is_set)
    try:
        await asyncio.wait_for(periodic_pass.wait(), 10)
        assert not operations.fenced_accounts(), "periodic erasure did not finish startup work"
        assert passes == [False] * (retention_maintenance.STARTUP_DELETION_PASSES + 1) + [True]
    finally:
        stopped.set()
        assert await retention_maintenance.shutdown_default_retention_maintenance()


@pytest.mark.asyncio
async def test_each_acknowledged_deletion_requests_report_maintenance_once_while_fenced(tmp_path):
    from app.analytics.opaque_refs import account_ref
    from app.persistence.deletion_operations import ManagedDeletionOperations
    from app.persistence.factory import open_canonical_history
    from app.persistence.retention import CreatorVaultRetention
    from app.services.derived_deletion import DerivedDeletionService

    database = open_canonical_history(tmp_path / "canonical.sqlite3").database
    operations = ManagedDeletionOperations(database)
    requested = []

    async def project(account_id):
        pass

    def erase(account_id, revision, **kwargs):
        return {
            "account_ref": account_ref(account_id), "target_revision": revision,
            "account_revision": revision, "store_identity": "synthetic-store",
            "deletion_evidence": operations.evidence(account_id, revision),
        }

    def maintain_reports(account_id):
        requested.append((account_id, operations.fenced_accounts()))
        if len(requested) == 1:
            raise RuntimeError("synthetic request failure")

    service = DerivedDeletionService(
        operations, project_committed=project, reconcile_findings=erase, maintain_reports=maintain_reports,
    )
    for message in ("message-1", "message-2"):
        CreatorVaultRetention(database).delete_message("owner", message)
        # The second run finds the deletion complete.
        for _ in range(2):
            await service.finish("owner")
            assert not operations.fenced_accounts()
    assert requested == [("owner", {"owner"})] * 2


def test_delete_all_reports_incomplete_and_retries_after_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_message()
    csrf = csrf_token(policy())
    original_projection = transport_manager.project_committed_state

    async def fail_projection(account_id: str):
        del account_id
        raise RuntimeError("injected projection failure")

    with TestClient(app) as client:
        assert client.post(
            "/api/v1/settings/creator-vault/commands",
            headers={"X-CSRF-Token": csrf},
            json={"action": "enable_finite", "finite_horizon_days": 365},
        ).status_code == 200
        monkeypatch.setattr(transport_manager, "project_committed_state", fail_projection)
        deletion = client.post(
            "/api/v1/settings/creator-vault/commands",
            headers={"X-CSRF-Token": csrf},
            json={"action": "delete_all"},
        )
        assert deletion.status_code == 200
        operation = deletion.json()["deletion_operation"]
        assert operation["status"] == "incomplete"
        assert deletion.json()["status"]["deletion_operation"] == operation
        assert message_exists() is False
        operation_id = operation["operation_id"]

    monkeypatch.setattr(transport_manager, "project_committed_state", original_projection)
    with TestClient(app) as client:
        retry = client.post(
            f"/api/v1/settings/creator-vault/deletions/{operation_id}/retry",
            headers={"X-CSRF-Token": csrf},
        )
        assert retry.status_code == 200
        assert retry.json()["status"] == "complete"
        assert client.get("/api/v1/settings/creator-vault").json()["deletion_operation"] is None
        seed_message()
        assert message_exists() is False
