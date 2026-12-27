"""Synthetic findings across canonical deletion, durable cleanup and retries."""

from contextlib import contextmanager
from dataclasses import replace
from uuid import uuid4
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
import json
import os
import shutil

import pytest

from app.analytics import nlp_erasure, sqlite_projection_store as storage
from app.analytics.nlp_erasure import FindingsErasure
from app.analytics.database import ProjectionsDatabase
from app.analytics.factory import create_analytics_stores
from app.analytics.nlp_findings_store import FindingsStore
from app.analytics.pipeline import AnalyticsPipeline
from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore
from app.analytics.opaque_refs import account_ref, message_ref
from app.analytics.validation_receipt import content_stamp
from app.core import lifecycle_receipts
from app.persistence import sqlite_api
from app.persistence.database import _TrackedConnection
from app.persistence.deletion_operations import ManagedDeletionOperations
from app.persistence.factory import open_bridge_repositories
from app.persistence.private_files import apply_private_file_security
from app.persistence.retention import CreatorVaultRetention
from app.services.derived_deletion import DerivedDeletionService
from app.services.retention_maintenance import RetentionMaintenance
from tests.analytics_coverage_fixture import seed_coverage
from tests.continuous_analytics_fixture import ACCOUNT, NOW, advance, cleanup, cold_equal, insert_message, make_fixture
from tests.test_append_materialization_work import _assert_bindings
from tests.test_nlp_processing_publication import fixture
from tests.test_report_maintenance import MESSAGES, authority_basis, build, drain as process_findings, env, maintained
from tests.test_text_analysis_execution_authority import make_authority_basis

from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = pytest.mark.ci_tier("integration")


def run_report(f, *, process=True, basis=None):
    path = f.stores.database.path.parent
    basis = basis or make_authority_basis(path)
    x = build(path, basis, fixture=f)
    x.basis = basis
    if process:
        assert x.runner.process_batch(ACCOUNT, maximum=1)
        assert x.runner.process_batch(ACCOUNT, maximum=1)
        maintained(x, x.cut)
    return x


def resources(f, **kwargs):
    kwargs.setdefault("budget_seconds", 60)
    erasure = FindingsErasure(f.source, f.stores.projections, clock=lambda: f.clock.now)
    operations = ManagedDeletionOperations(f.repositories.database)

    async def bridge(account):
        return f.repositories.projection.catch_up(account)

    service = DerivedDeletionService(
        operations, project_committed=bridge, reconcile_findings=erasure.step, **kwargs
    )
    return erasure, operations, service


def delete_all(f):
    operation = str(uuid4())
    CreatorVaultRetention(
        f.repositories.database, clock=lambda: f.clock.now
    ).delete_all(ACCOUNT, provenance="creator_delete:" + operation)
    return operation


async def drain(service, operation=None):
    for _ in range(40):
        result = (await service.finish(ACCOUNT, operation)).operation
        if operation and result.status == "complete":
            return result
        target = service.operations.target(ACCOUNT)
        with service.operations.database.read() as db:
            done = db.execute(
                "SELECT completed_revision FROM derived_deletion_work WHERE creator_account_id=?",
                (ACCOUNT,),
            ).fetchone()
        if not operation and done and done[0] == target[0]:
            return None
    raise AssertionError("cleanup did not converge")


@pytest.mark.asyncio
async def test_account_erasure_requires_both_receipts_and_preserves_baseline(fixture):
    fixture.pipeline.project_account(ACCOUNT)
    baseline_id = fixture.stores.database.active_generation(ACCOUNT).generation_id
    x = run_report(fixture)
    r, profile = x.runner, x.profile
    with fixture.stores.database.read() as db:
        baseline = dict(
            db.execute(
                "SELECT * FROM projection_generations WHERE generation_id=?",
                (baseline_id,),
            ).fetchone()
        )
    erasure, operations, service = resources(fixture, max_steps=1)
    operation = delete_all(fixture)
    fixture.repositories.projection.catch_up(ACCOUNT)
    assert operations.get(ACCOUNT, operation).status != "complete"
    first = await service.finish(ACCOUNT, operation)
    assert not first.finished and first.operation.status == "incomplete"
    assert r.findings.claim(ACCOUNT) is None
    with pytest.raises(ValueError, match="nlp_erasure_pending"):
        r.findings.select(ACCOUNT, profile)
    await drain(service, operation)
    assert operations.get(ACCOUNT, operation).status == "complete"
    with fixture.stores.database.read() as db:
        for table in (
            "nlp_accounts",
            "nlp_jobs",
            "nlp_sources",
            "nlp_report_state",
            "nlp_report_sources",
            "nlp_report_findings",
            "nlp_queue_positions",
            "nlp_subjects", "nlp_subject_senders", "nlp_subject_totals", "nlp_report_fan_coverage",
        ):
            assert db.execute("SELECT count(*) FROM " + table).fetchone()[0] == 0
        assert (
            db.execute("SELECT selection_epoch FROM nlp_epoch_ledger").fetchone()[0]
            >= 1
        )
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert (
            dict(
                db.execute(
                    "SELECT * FROM projection_generations WHERE generation_id=?",
                    (baseline_id,),
                ).fetchone()
            )
            == baseline
        )
    r.findings.select(ACCOUNT, profile)
    assert r.findings.state(ACCOUNT)["selection_epoch"] > 1
    assert (await service.finish(ACCOUNT, operation)).operation.status == "complete"


@pytest.mark.asyncio
async def test_deletion_stays_open_while_an_unusable_file_remains(tmp_path, monkeypatch):
    f = make_fixture(tmp_path, conversations=1, messages=2)
    paths = [tmp_path / name for name in ("projections.sqlite3", "analytics-projections.sqlite3")]

    def open_analysis():
        stores = create_analytics_stores(
            "sqlite", projections_path=paths[1], activation=f.repositories.projection_activation,
            canonical_identity_reader=f.source.read_identity, retention_clock=lambda: f.clock.now, lazy=True)
        stores.projections.ensure_ready()
        f.stores = replace(stores, database=stores.projections.database)
        f.pipeline = AnalyticsPipeline(f.source, projections=stores.projections, clock=lambda: f.clock.now)

    open_analysis()
    with f.repositories.database.transaction() as db:
        db.execute("""INSERT INTO projection_work(creator_account_id,canonical_revision,work_kind,conversation_id,created_at)
                      VALUES(?,1,'reseed',NULL,?)""", (ACCOUNT, NOW.isoformat()))

    def pages():
        f.repositories.projection.catch_up(ACCOUNT)
        inbox = f.repositories.projection.window_snapshot(ACCOUNT)["conversations"]
        summary = f.pipeline.project_account(ACCOUNT).artifact.projection
        return len(inbox), summary.creator_metrics, summary.conversation_metrics

    x, before = run_report(f), pages()
    assert before[0] == 1
    f.stores.projections.close()
    for path in paths:
        damaged = bytearray(path.read_bytes())
        damaged[100:164] = b"x" * 64
        path.write_bytes(damaged)
    unlink = Path.unlink

    def in_use(path, *args, **options):
        if ".quarantine" in path.name:
            raise PermissionError(13, "synthetic open handle")
        unlink(path, *args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", in_use)
        f.repositories = open_bridge_repositories(f.repositories.history, paths[0])
        open_analysis()
        assert pages() == before
        with f.stores.projections.lifecycle_store() as store:
            _, operations, service = resources(SimpleNamespace(**vars(f) | {"stores": SimpleNamespace(projections=store)}))
        maintenance = RetentionMaintenance(f.repositories.database, managed_recovery_roots=(tmp_path,))
        operation = delete_all(f)
        await service.finish(ACCOUNT, operation)
        maintenance.run_once()
        await service.run_pending()
        assert len(list(tmp_path.glob(".*.quarantine"))) == 2
        assert operations.get(ACCOUNT, operation).status != "complete"
        # Only the report of the deletion waits. No reader does.
        assert not operations.fenced_accounts()
        assert not f.repositories.database.projection_deletion_fenced(ACCOUNT)
        assert pages()[0] == 0
        FindingsStore(f.stores.projections.database, source=f.source).select(ACCOUNT, x.profile)
    maintenance.run_once()
    assert not list(tmp_path.glob(".*.quarantine*"))
    await service.run_pending()
    assert operations.get(ACCOUNT, operation).status == "complete"
    cleanup(f)


@pytest.mark.asyncio
async def test_scoped_cleanup_without_locators_preserves_the_unaffected_record(fixture):
    run_report(fixture)
    with fixture.stores.database.transaction() as db:
        records = dict(db.execute("SELECT message_id,record_sha256 FROM nlp_report_sources WHERE status='record'"))
        assert len(records) == 2
        db.execute("DELETE FROM nlp_jobs")
        db.execute("DELETE FROM nlp_sources")
    CreatorVaultRetention(fixture.repositories.database, clock=lambda: fixture.clock.now).delete_message(ACCOUNT, "m-0-0")
    _, _, service = resources(fixture, max_steps=1)
    await drain(service)
    del records["m-0-0"]
    with fixture.stores.database.read() as db:
        assert dict(db.execute("SELECT message_id,record_sha256 FROM nlp_report_sources")) == records
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.asyncio
async def test_cleanup_replays_durable_receipt_after_canonical_ack_failure(
    fixture, monkeypatch
):
    run_report(fixture)
    _, operations, service = resources(fixture)
    operation = delete_all(fixture)
    original = operations.acknowledge

    def crash(*args, **kwargs):
        raise RuntimeError("simulated acknowledgement interruption")

    monkeypatch.setattr(operations, "acknowledge", crash)
    for _ in range(25):
        await service.finish(ACCOUNT, operation)
        with fixture.stores.database.read() as db:
            state = db.execute("SELECT phase,receipt FROM nlp_erasure_state").fetchone()
        if state and state["phase"] == "complete":
            break
    assert state["phase"] == "complete"
    assert operations.get(ACCOUNT, operation).status != "complete"
    reopened = ProjectionsDatabase(fixture.stores.database.path)
    with reopened.read() as db:
        assert (
            db.execute("SELECT receipt FROM nlp_erasure_state").fetchone()[0]
            == state["receipt"]
        )
    monkeypatch.setattr(operations, "acknowledge", original)
    _, fresh_operations, restarted = resources(fixture)
    assert (await restarted.finish(ACCOUNT, operation)).operation.status == "complete"
    assert (await restarted.finish(ACCOUNT, operation)).operation.status == "complete"
    with fixture.repositories.database.read() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM derived_deletion_acknowledgements WHERE operation_id=?",
                (operation,),
            ).fetchone()[0]
            == 1
        )


@pytest.mark.asyncio
async def test_newer_barrier_cannot_be_acknowledged_by_old_receipt(fixture):
    _, operations, service = resources(fixture)
    first = delete_all(fixture)
    first_target = operations.target(ACCOUNT)[0]
    second = delete_all(fixture)
    assert operations.target(ACCOUNT)[0] > first_target
    assert not operations.acknowledge(ACCOUNT, first_target, "example", "receipt")
    await drain(service, second)
    assert operations.get(ACCOUNT, first).status == "complete"
    assert operations.get(ACCOUNT, second).status == "complete"
    with fixture.repositories.database.read() as db:
        rows = db.execute(
            "SELECT operation_id,creator_account_id,deletion_revision FROM derived_deletion_acknowledgements ORDER BY deletion_revision"
        ).fetchall()
        assert (
            len(rows) == 2
            and rows[0]["operation_id"] == first
            and rows[1]["operation_id"] == second
        )


def test_lifecycle_open_distinguishes_verified_absence_from_locked_storage(
    fixture, tmp_path
):
    options = dict(
        activation=fixture.repositories.projection_activation,
        canonical_identity_reader=fixture.source.read_identity,
        busy_timeout_ms=5,
    )
    missing = LazySQLiteAnalyticsProjectionStore(
        tmp_path / "missing.sqlite3", **options
    )
    with missing.lifecycle_store() as store:
        assert store is None
    assert not missing.path.exists()
    locked = LazySQLiteAnalyticsProjectionStore(fixture.stores.database.path, **options)
    identity = locked.path.stat().st_ino
    with fixture.stores.database.transaction():
        with locked.lifecycle_store() as store:
            # WAL reads may open successfully, but cannot acknowledge empty
            # state or begin erasure ahead of an uncommitted writer.
            with pytest.raises(Exception):
                FindingsErasure(
                    fixture.source, store, clock=lambda: fixture.clock.now
                ).step(ACCOUNT, 1, account_wide=1)
    assert locked.path.exists() and locked.path.stat().st_ino == identity
    with locked.lifecycle_store() as store:
        assert store is not None
    locked.close()


@pytest.mark.asyncio
async def test_retention_barriers_resume_without_new_notifications(fixture):
    run_report(fixture)
    fixture.clock.now += timedelta(days=100)
    assert CreatorVaultRetention(
        fixture.repositories.database, clock=lambda: fixture.clock.now
    ).enforce(ACCOUNT)
    _, operations, service = resources(fixture)
    for _ in range(30):
        await service.run_pending()
        with fixture.repositories.database.read() as db:
            row = db.execute(
                "SELECT target_revision,completed_revision FROM derived_deletion_work WHERE creator_account_id=?",
                (ACCOUNT,),
            ).fetchone()
        if row["target_revision"] == row["completed_revision"]:
            break
    assert row["target_revision"] == row["completed_revision"]
    with fixture.stores.database.read() as db:
        assert db.execute("SELECT count(*) FROM nlp_report_sources").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("ack_lag", [False, True])
@pytest.mark.parametrize("initial_payload", [False, True])
async def test_completed_account_erase_does_not_erase_later_import_on_scoped_deletion(
    fixture, monkeypatch, ack_lag, initial_payload
):
    if initial_payload:
        x = run_report(fixture)
    erasure, operations, service = resources(fixture)
    operation = delete_all(fixture)
    acknowledge = operations.acknowledge
    if ack_lag:
        monkeypatch.setattr(
            operations,
            "acknowledge",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError("simulated commit interruption")
            ),
        )
        for _ in range(5):
            await service.finish(ACCOUNT, operation)
            with fixture.stores.database.read() as db:
                row = db.execute("SELECT phase FROM nlp_erasure_state").fetchone()
            if row and row[0] == "complete":
                break
        assert (
            row[0] == "complete"
            and operations.get(ACCOUNT, operation).status != "complete"
        )
    else:
        await drain(service, operation)
    fixture.clock.now += timedelta(seconds=1)
    retention = CreatorVaultRetention(
        fixture.repositories.database, clock=lambda: fixture.clock.now
    )
    retention.set_policy(
        ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="enable-import"
    )
    for n in range(2):
        retention.import_message(
            ACCOUNT,
            action_ref="new-import-" + str(n),
            conversation={
                "chat_id": "import-chat",
                "platform_user_id": "import-participant",
            },
            message={
                "message_id": "new-" + str(n),
                "chat_id": "import-chat",
                "sender_platform_user_id": "import-participant",
                "text": "Thanks pricing",
                "sent_at": fixture.clock.now.isoformat(),
                "direction": "inbound",
            },
        )
    if initial_payload:
        prior = x.enrollment.enrollment_id
        with fixture.repositories.database.read() as db:
            assert db.execute('SELECT state FROM text_analysis_enrollments WHERE enrollment_id=?',
                              (prior,)).fetchone()[0] == 'retired'
            assert db.execute('SELECT state FROM findings_selections').fetchone()[0] == 'removed'
    # The later import needs its own enrollment and choice, even for the same profile.
    x = run_report(fixture, process=False, basis=x.basis if initial_payload else None)
    if initial_payload:
        assert x.enrollment.enrollment_id != prior
    r = x.runner
    assert r.process_batch(ACCOUNT, maximum=1)
    assert r.process_batch(ACCOUNT, maximum=1)
    maintained(x, fixture.clock.now.timestamp())
    before = r.findings.state(ACCOUNT)
    with fixture.stores.database.read() as db:
        (keep, digest), (doomed, _) = db.execute(
            "SELECT message_id,record_sha256 FROM nlp_report_sources WHERE status='record' ORDER BY message_id")
    fixture.clock.now += timedelta(seconds=1)
    retention.delete_message(ACCOUNT, doomed)
    if ack_lag:
        monkeypatch.setattr(operations, "acknowledge", acknowledge)
        assert operations.target(ACCOUNT)[1] == 1  # Canonical receipt still lags.
    await drain(service)
    after = r.findings.state(ACCOUNT)
    assert (
        after["profile_json"] == before["profile_json"]
        and after["selection_epoch"] == before["selection_epoch"]
    )
    with fixture.stores.database.read() as db:
        assert dict(db.execute("SELECT message_id,record_sha256 FROM nlp_report_sources")) == {keep: digest}
        assert dict(db.execute("SELECT message_id,state FROM nlp_sources JOIN nlp_jobs "
                               "USING(account_ref,source_ref)")) == {keep: 'done'}
        assert (
            db.execute(
                "SELECT covered_account_revision FROM nlp_erasure_state"
            ).fetchone()[0]
            == 1
        )
    assert operations.get(ACCOUNT, operation).status == "complete"


def test_expired_service_budget_stops_before_calling_cleanup(fixture):
    operation = delete_all(fixture)
    _, operations, service = resources(fixture, budget_seconds=0)
    calls = []
    service.reconcile_findings = lambda *args, **kwargs: calls.append(True)
    assert not service.reconcile(ACCOUNT) and not calls
    assert operations.get(ACCOUNT, operation).status != "complete"


@pytest.mark.asyncio
async def test_tiny_account_erasure_completes_in_one_bounded_service_pass(fixture):
    run_report(fixture)
    _, operations, service = resources(fixture)
    operation = delete_all(fixture)
    result = await service.finish(ACCOUNT, operation)
    assert result.finished and result.operation.status == "complete"


@pytest.mark.parametrize("beside", ["finishes", "finishes as time runs out", "removes more", "closes the store"])
@pytest.mark.asyncio
async def test_a_request_answers_what_the_store_says_after_its_steps(fixture, monkeypatch, beside):
    """The erasure worker has its whole pass between two steps of the request, or something happens after the last one."""
    _, operations, worker = resources(fixture)
    _, unread, request = resources(fixture)
    operation, reconcile = delete_all(fixture), request.reconcile

    def step(account, revision, **kwargs):
        assert worker.reconcile(ACCOUNT)
        if beside == "finishes as time runs out":
            raise ValueError("nlp_findings_deadline")

    def then_remove_more(account, **options):
        assert reconcile(account, **options)
        CreatorVaultRetention(fixture.repositories.database, clock=lambda: fixture.clock.now).delete_message(ACCOUNT, "another")

    def then_close(account, **options):
        assert reconcile(account, **options)
        monkeypatch.setattr(unread, "target", lambda *args, **options: 1 / 0)

    if beside == "removes more":
        request.reconcile = then_remove_more
    elif beside == "closes the store":
        request.reconcile = then_close
    else:
        request.reconcile_findings = step
    result = await request.finish(ACCOUNT, operation)
    done = beside.startswith("finishes")
    assert result.finished is done and result.operation.status == ("complete" if done else "incomplete")
    assert (operations.target(ACCOUNT, pending_only=True) is not None) is (beside == "removes more")


@pytest.mark.asyncio
async def test_bridge_failure_does_not_lose_completed_analytics_receipt(fixture):
    run_report(fixture)
    _, operations, service = resources(fixture)
    operation = delete_all(fixture)
    bridge = service.project_committed

    async def unavailable(account):
        raise RuntimeError("simulated bridge interruption")

    service.project_committed = unavailable
    result = await service.finish(ACCOUNT, operation)
    assert not result.finished and result.operation.status == "incomplete"
    with fixture.stores.database.read() as db:
        receipt = db.execute("SELECT receipt FROM nlp_erasure_state").fetchone()[0]
    assert receipt
    service.project_committed = bridge
    assert (await service.finish(ACCOUNT, operation)).operation.status == "complete"
    with fixture.stores.database.read() as db:
        assert (
            db.execute("SELECT receipt FROM nlp_erasure_state").fetchone()[0] == receipt
        )


@pytest.mark.asyncio
async def test_maintenance_timeout_retains_worker_then_drains_without_replay(
    monkeypatch,
):
    import asyncio
    import threading
    import app.services.retention_maintenance as maintenance

    started = threading.Event()
    release = threading.Event()
    calls = []

    def blocked():
        calls.append(True)
        started.set()
        assert release.wait(5)

    monkeypatch.setattr(maintenance, "_DEFAULT_INFLIGHT", set())
    task = asyncio.create_task(maintenance._owned(asyncio.to_thread(blocked)))
    monkeypatch.setattr(maintenance, "_DEFAULT_TASK", task)
    try:
        assert await asyncio.to_thread(started.wait, TEST_WAIT_SECONDS)
        assert not await maintenance.shutdown_default_retention_maintenance(
            timeout=0.01
        )
        assert maintenance._DEFAULT_INFLIGHT
        with pytest.raises(RuntimeError, match="retention_maintenance_not_drained"):
            await maintenance.start_default_retention_maintenance()
        assert calls == [True]
    finally:
        release.set()
        assert await maintenance.shutdown_default_retention_maintenance(timeout=2)
    assert not maintenance._DEFAULT_INFLIGHT and calls == [True]


@pytest.mark.asyncio
async def test_main_does_not_close_dependencies_while_maintenance_survives(monkeypatch):
    import app.main as main
    import app.services.retention_maintenance as maintenance

    calls = []

    async def not_drained(**kwargs):
        return False

    async def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError("dependency closed under surviving work")

    monkeypatch.setattr(
        maintenance, "shutdown_default_retention_maintenance", not_drained
    )
    monkeypatch.setattr(main.transport_manager, "stop", forbidden)
    monkeypatch.setattr(
        main.analytics_runtime, "shutdown_default_analytics_runtime", forbidden
    )
    await main.shutdown_event()
    assert not main.app.state.runtime_shutdown_drained and not calls


def test_corrupt_store_is_not_treated_as_absent_or_recreated(fixture, tmp_path):
    path = tmp_path / "corrupt.sqlite3"
    raw = b"invented unreadable encrypted storage"
    path.write_bytes(raw)
    lazy = LazySQLiteAnalyticsProjectionStore(
        path,
        activation=fixture.repositories.projection_activation,
        canonical_identity_reader=fixture.source.read_identity,
        busy_timeout_ms=5,
    )
    with pytest.raises(Exception):
        with lazy.lifecycle_store():
            pytest.fail("corrupt storage was admitted")
    assert path.read_bytes() == raw
    assert not list(tmp_path.glob("*quarantine*"))
    lazy.close()


def test_evidence_import_admission_keeps_ordinary_and_newer_deletion_barriers(fixture):
    from app.analytics.evidence_contracts import EvidenceLocation
    from app.analytics.query_execution import QuestionBudget, QuestionLimits

    retention = CreatorVaultRetention(
        fixture.repositories.database, clock=lambda: fixture.clock.now
    )
    retention.delete_all(ACCOUNT)
    retention.set_policy(
        ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="enable"
    )
    fixture.clock.now += timedelta(seconds=1)

    def import_message(action):
        retention.import_message(
            ACCOUNT,
            action_ref=action,
            conversation={
                "chat_id": "import-chat",
                "platform_user_id": "import-participant",
            },
            message={
                "message_id": "import-message",
                "chat_id": "import-chat",
                "sender_platform_user_id": "import-participant",
                "text": "Thanks pricing",
                "sent_at": fixture.clock.now.isoformat(),
                "direction": "inbound",
            },
        )

    def read():
        return fixture.source.read_evidence_message(
            ACCOUNT,
            EvidenceLocation(
                conversation_id="import-chat", message_id="import-message"
            ),
            QuestionBudget(QuestionLimits(max_records=8, wall_clock_ms=1000)),
        )

    import_message("first")
    assert read() is not None
    with fixture.repositories.database.read() as db:
        original = dict(
            db.execute(
                "SELECT * FROM account_messages WHERE message_id='import-message'"
            ).fetchone()
        )
    fixture.clock.now += timedelta(seconds=1)
    retention.delete_message(ACCOUNT, "import-message")
    with fixture.repositories.database.transaction() as db:
        ordinary = dict(original, lifecycle_origin="ordinary")
        names = ",".join(ordinary)
        marks = ",".join("?" for _ in ordinary)
        db.execute(
            "INSERT INTO account_messages(" + names + ") VALUES(" + marks + ")",
            tuple(ordinary.values()),
        )
        assert not db.execute(
            "SELECT 1 FROM account_messages WHERE message_id='import-message'"
        ).fetchone()
        db.execute(
            "INSERT INTO account_messages(" + names + ") VALUES(" + marks + ")",
            tuple(original.values()),
        )
    assert read() is None  # A restored older import does not erase the newer barrier.
    with fixture.repositories.database.transaction() as db:
        db.execute("DELETE FROM account_messages WHERE message_id='import-message'")
    fixture.clock.now += timedelta(seconds=1)
    import_message("second")
    assert read() is not None


@pytest.mark.asyncio
async def test_pending_erasure_fences_late_completion_and_report_publication(fixture):
    x = run_report(fixture, process=False)
    r = x.runner
    assert r.reconcile(ACCOUNT)
    claim = r.findings.claim(ACCOUNT)
    _, _, service = resources(fixture, max_steps=1)
    operation = delete_all(fixture)
    assert not service.reconcile(ACCOUNT)
    assert not r.findings.valid_claim(claim)
    assert not r.findings.finish_claim(claim, "assessed")
    assert x.maintenance.run(ACCOUNT).reason == 'report_erasure_pending'
    await drain(service, operation)
    r.findings.select(ACCOUNT, x.profile)
    assert r.findings.state(ACCOUNT)["selection_epoch"] > claim.selection_epoch
    assert not r.findings.valid_claim(claim)


@pytest.mark.asyncio
async def test_corrupt_ownership_cannot_satisfy_deletion_acknowledgement(fixture):
    run_report(fixture)
    with fixture.stores.database.transaction() as db:
        db.execute("DROP TRIGGER generation_content_nlp_erasure_update")
    _, operations, service = resources(fixture)
    operation = delete_all(fixture)
    assert (await service.finish(ACCOUNT, operation)).operation.status == "incomplete"
    assert operations.get(ACCOUNT, operation).status != "complete"
    with fixture.repositories.database.read() as db:
        assert not db.execute(
            "SELECT 1 FROM derived_deletion_acknowledgements WHERE operation_id=?",
            (operation,),
        ).fetchone()
    with fixture.stores.database.read() as db:
        assert db.execute("SELECT count(*) FROM nlp_report_sources").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM nlp_report_state").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_cancelled_service_request_keeps_cleanup_owned(fixture, monkeypatch):
    import asyncio
    import threading
    import app.services.retention_maintenance as maintenance

    _, _, service = resources(fixture)
    started, release = threading.Event(), threading.Event()
    calls = []

    def reconcile(account, *, startup_cancel):
        assert startup_cancel is None
        calls.append(account)
        started.set()
        assert release.wait(5)
        return False

    monkeypatch.setattr(service, "reconcile", reconcile)
    monkeypatch.setattr(maintenance, "_DEFAULT_INFLIGHT", set())
    monkeypatch.setattr(maintenance, "_DEFAULT_TASK", None)
    request = asyncio.create_task(service.finish(ACCOUNT))
    try:
        assert await asyncio.to_thread(started.wait, TEST_WAIT_SECONDS)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert not await maintenance.shutdown_default_retention_maintenance(
            timeout=0.01
        )
        assert maintenance._DEFAULT_INFLIGHT
    finally:
        release.set()
        assert await maintenance.shutdown_default_retention_maintenance(timeout=2)
    assert calls == [ACCOUNT]


def test_absence_acknowledgement_serializes_new_store_creation(
    fixture, tmp_path, monkeypatch
):
    import threading
    from types import SimpleNamespace
    import app.analytics.runtime as runtime

    lazy = LazySQLiteAnalyticsProjectionStore(
        tmp_path / "absent.sqlite3",
        activation=fixture.repositories.projection_activation,
        canonical_identity_reader=fixture.source.read_identity,
    )
    monkeypatch.setattr(
        runtime, "_DEFAULT_CONFIGURATION", SimpleNamespace(backend="sqlite")
    )
    monkeypatch.setattr(
        runtime,
        "analytics_runtime",
        lambda: SimpleNamespace(
            pipeline=SimpleNamespace(projections=lazy), source=fixture.source
        ),
    )
    operation = delete_all(fixture)
    operations = ManagedDeletionOperations(fixture.repositories.database)
    revision, wide = operations.target(ACCOUNT)
    attempted, created = threading.Event(), threading.Event()
    threads = []

    def create():
        attempted.set()
        lazy.ensure_ready()
        created.set()

    def acknowledge(receipt):
        thread = threading.Thread(target=create)
        threads.append(thread)
        thread.start()
        assert attempted.wait(TEST_WAIT_SECONDS)
        assert not created.wait(0.05)
        assert operations.acknowledge(ACCOUNT, revision, "absent", json.dumps(receipt))

    try:
        receipt = runtime.reconcile_findings_erasure(
            ACCOUNT, revision, account_wide=wide, acknowledge_absence=acknowledge
        )
        assert receipt["store_identity"] == "absent"
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive()
        assert created.is_set()
        assert operations.target(ACCOUNT)[1] == 0
        with fixture.repositories.database.read() as db:
            assert db.execute(
                "SELECT 1 FROM derived_deletion_acknowledgements WHERE operation_id=?",
                (operation,),
            ).fetchone()
    finally:
        lazy.close()


def test_absence_receipt_cannot_acknowledge_newer_target(fixture):
    _, operations, _ = resources(fixture)
    delete_all(fixture)

    def absence(account, revision, *, account_wide, deadline, acknowledge_absence):
        delete_all(fixture)
        receipt = {
            "account_ref": account_ref(account),
            "target_revision": revision,
            "store_identity": "absent",
            "account_revision": account_wide,
        }
        assert not acknowledge_absence(receipt)
        return receipt

    service = DerivedDeletionService(
        operations, project_committed=None, reconcile_findings=absence
    )
    assert not service.reconcile(ACCOUNT)
    with fixture.repositories.database.read() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM derived_deletion_acknowledgements"
            ).fetchone()[0]
            == 0
        )
        row = db.execute("SELECT * FROM derived_deletion_work").fetchone()
        assert row["completed_revision"] < row["target_revision"]



def _seed_previous_catalog(f, database):
    """Two completed, source-bound v35 jobs. No use of post-upgrade queue indexes."""
    import hashlib
    from app.analytics.nlp_record_validation import validate_source_bound_record
    from app.analytics.query_execution import QuestionBudget, QuestionLimits
    from tests.test_nlp_record_validation import case, frame
    budget = QuestionBudget(QuestionLimits(max_records=100, wall_clock_ms=5000))
    ref = account_ref(ACCOUNT)
    with database.transaction() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 35
        for index, location in enumerate(f.source.nlp_location_page(ACCOUNT)):
            message = f.source.read_evidence_message(ACCOUNT, location, budget)
            profile, _, document = case(message=message)
            for task in document['tasks']:
                task['result']['payload'].update(outcome='assessed_no_match', findings=[], reason='none')
            raw = frame(document)
            record = validate_source_bound_record(profile, message, raw)
            digest = hashlib.sha256(raw).hexdigest()
            if index == 0:
                db.execute("INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode,completion_revision) "
                           "VALUES(?,?,1,'enabled',2)", (ref, profile.model_dump_json()))
            source = record.source
            db.execute("INSERT INTO nlp_sources(account_ref,source_ref,source_version,speaker_ref,conversation_id,message_id,lane) "
                       "VALUES(?,?,?,?,?,?,'live')", (ref, source.source_ref, source.source_version, source.speaker_ref,
                                                  location.conversation_id, location.message_id))
            db.execute("INSERT INTO nlp_jobs(account_ref,source_ref,source_version,selection_epoch,admission_epoch,state,lane,record_digest) "
                       "VALUES(?,?,?,1,0,'done','live',?)", (ref, source.source_ref, source.source_version, digest))
            db.execute('INSERT INTO nlp_records VALUES(?,?,?)', (ref, digest, raw))
        assert db.execute('SELECT count(*) FROM nlp_records').fetchone()[0] == 2


@pytest.fixture
def prior_erasure_store(tmp_path):
    import shutil

    catalog = tmp_path / "prior"
    catalog.mkdir()
    for path in (Path(__file__).resolve().parents[1] / "app/analytics/sql").glob("*.sql"):
        if int(path.name[:4]) <= 35:
            shutil.copyfile(path, catalog / path.name)
    return ProjectionsDatabase(tmp_path / "prior.sqlite3", migrations_dir=catalog)


def test_upgrade_discards_only_completed_erasure_positions(prior_erasure_store):
    from app.analytics.validation_receipt import content_stamp
    from tests.retired_graph_fixture import earlier_catalog

    positions = [
        ("complete", '["1","2"]', ""),
        ("complete", "[]", "a" * 64),
        ("complete", '["3","4"]', "b" * 64),
        ("complete", "[]", ""),
        ("index", "[]", "c" * 64),
        ("scan", '["5","6"]', ""),
        ("erase", '["7","8"]', "d" * 64),
    ]
    with prior_erasure_store.transaction() as db:
        for i, (phase, cursor, record) in enumerate(positions, 1):
            db.execute(
                """INSERT INTO nlp_erasure_state
                   (account_ref,target_revision,account_wide,phase,identity,cursor,
                    scan_epoch,record_cursor,due_at,receipt,indexed_schema,covered_account_revision)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (str(i), i + 10, i, phase, f"identity-{i}", cursor, i + 20, record,
                 None, json.dumps({"revision": i}) if phase == "complete" else None, i + 30, i + 40),
            )

    def read(database):
        with database.read() as db:
            rows = db.execute("SELECT * FROM nlp_erasure_state ORDER BY account_ref")
            store = tuple(db.execute('SELECT store_id,schema_identity FROM projection_store_identity').fetchone())
            return [dict(row) for row in rows], (*store, db.execute('PRAGMA schema_version').fetchone()[0],
                db.execute('SELECT value FROM generation_content_epoch WHERE singleton=1').fetchone()[0])

    before, stamp = read(prior_erasure_store)
    # Check the data-only upgrade first, before later schema changes.
    import shutil
    catalog = prior_erasure_store.path.parent / "prior"
    source = Path(__file__).resolve().parents[1] / "app/analytics/sql/0036_completed_erasure_positions.sql"
    shutil.copyfile(source, catalog / source.name)
    current = ProjectionsDatabase(prior_erasure_store.path, migrations_dir=catalog)
    rows, updated = read(current)
    assert rows == [
        dict(row, cursor="[]", record_cursor="") if row["phase"] == "complete" else row
        for row in before
    ]
    assert updated[:3] == stamp[:3]
    assert updated[3] == stamp[3] + 3
    assert read(ProjectionsDatabase(current.path, migrations_dir=catalog)) == (rows, updated)
    prior = ProjectionsDatabase(current.path, migrations_dir=earlier_catalog(current.path.parent, 42))
    previous_rows, stamp = read(prior)
    expected = []
    for row in rows:
        item = {key: value for key, value in row.items() if key not in ('record_cursor', 'indexed_schema')}
        if item['phase'] != 'complete':
            item.update(phase='erase', identity='', cursor='[]')
        expected.append(item)
    assert previous_rows == expected and stamp[:2] == updated[:2]
    assert stamp[2] != updated[2] and stamp[3] == updated[3] + 3
    latest = ProjectionsDatabase(current.path)
    actual, recorded = read(latest)
    assert actual == previous_rows
    with latest.read() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 53
        assert content_stamp(db) == recorded


@pytest.mark.parametrize("whole, restart", [
    (False, None), (False, "index"), (False, "scan"), (False, "erase"),
    (True, None), (True, "index"), (True, "erase"),
])
def test_erasure_forgets_positions_only_at_completion(fixture, prior_erasure_store, monkeypatch, whole, restart):
    from types import SimpleNamespace
    if restart:
        _seed_previous_catalog(fixture, prior_erasure_store)
    else:
        run_report(fixture)
    if whole:
        delete_all(fixture)
    else:
        CreatorVaultRetention(fixture.repositories.database, clock=lambda: fixture.clock.now).delete_message(
            ACCOUNT, "m-0-0")
        # Exercise scan recovery with a deleted message, which the owner otherwise erases by key.
        monkeypatch.setattr("app.analytics.nlp_erasure._has_source_rows", lambda *_: True)
        monkeypatch.setattr(FindingsErasure, "_erase_keys", lambda *_: None)
    revision, wide = ManagedDeletionOperations(fixture.repositories.database).target(ACCOUNT)
    if restart:
        with prior_erasure_store.transaction() as db:
            db.execute("INSERT INTO nlp_erasure_state(account_ref,target_revision,account_wide,phase,identity,"
                       "cursor,record_cursor) VALUES(?,?,?,?,'prior','[1]','old')",
                       (account_ref(ACCOUNT), revision, wide, restart))
        database = ProjectionsDatabase(prior_erasure_store.path)
    else:
        database = fixture.stores.database
    reopened = False
    for _ in range(60):
        store = SimpleNamespace(database=database, proof_keeping_transaction=database.transaction)
        erasure = FindingsErasure(fixture.source, store, clock=lambda: fixture.clock.now)
        receipt = erasure.step(ACCOUNT, revision, account_wide=wide)
        with database.read() as db:
            row = dict(db.execute("SELECT * FROM nlp_erasure_state").fetchone())
        if receipt is not None:
            break
        if not reopened and (whole or row["cursor"] != "[]"):
            database = ProjectionsDatabase(database.path)
            with database.read() as db:
                assert dict(db.execute("SELECT * FROM nlp_erasure_state").fetchone()) == row
            reopened = True
    else:
        pytest.fail("erasure did not finish")
    assert reopened or (restart and whole)
    assert row["phase"] == "complete"
    assert json.loads(row["receipt"]) == receipt
    assert row["cursor"] == "[]"
    with database.read() as db:
        assert db.execute("SELECT count(*) FROM nlp_jobs").fetchone()[0] == (0 if whole else 1)
        assert db.execute("SELECT count(*) FROM nlp_sources").fetchone()[0] == (0 if whole else 1)


def test_empty_erasure_replaces_old_positions_in_the_same_receipt_write(fixture):
    erasure, _, _ = resources(fixture)
    with fixture.stores.database.transaction() as db:
        db.execute(
            """INSERT INTO nlp_erasure_state
               (account_ref,target_revision,account_wide,phase,cursor)
               VALUES (?,1,0,'complete',?)""",
            (account_ref(ACCOUNT), '["1","2"]'),
        )
    receipt = erasure.step(ACCOUNT, 2, account_wide=2)
    with fixture.stores.database.read() as db:
        row = db.execute("SELECT * FROM nlp_erasure_state").fetchone()
        assert row["phase"] == "complete" and row["target_revision"] == 2
        assert json.loads(row["receipt"]) == receipt
        assert row["cursor"] == "[]"


# The proof of the active publication outlives a write only when that write touches nothing it covers.
# These are the tables that a transaction of the erasure writes, also through a cascade or a trigger.
ERASURE_WRITES = {
    'nlp_erasure_state', 'nlp_accounts', 'nlp_epoch_ledger', 'nlp_jobs', 'nlp_sources', 'nlp_queue_positions',
    'nlp_report_state', 'nlp_report_sources', 'nlp_report_findings',
    'nlp_subjects', 'nlp_subject_senders', 'nlp_subject_totals', 'nlp_report_fan_coverage', 'nlp_report_task_coverage',
    # Counters, and the two views through which triggers change them.
    'analytics_capacity', 'analytics_capacity_delta', 'nlp_progress_inputs',
    # The stamp itself. The erasure's own progress raises it.
    'generation_content_epoch',
}
# SQLite's authorizer codes for the three statements that change a table.
CHANGES = {9: 'delete', 18: 'insert', 23: 'update'}
CHATS = {row[1]: row[0] for row in MESSAGES}


@contextmanager
def authorizer(db, record):
    def authorize(action, table, column, schema, source):
        record(action, table, column)
        return sqlite_api.SQLITE_OK

    db.set_authorizer(authorize)
    try:
        yield
    finally:
        db.set_authorizer(None)


def recorded_changes(erasure):
    """Collect what each transaction of the erasure changes, as SQLite authorizes it."""
    changes, transaction = set(), erasure.transaction

    def record(action, table, column):
        if action in CHANGES:
            changes.add((CHANGES[action], table, column))

    @contextmanager
    def observed():
        with transaction() as db, authorizer(db, record):
            yield db

    erasure.transaction = observed
    return changes


def covered_tables(f):
    """The tables that a complete check of the active publication reads or that raise the content stamp."""
    tables = set()

    def record(action, table, column):
        if action == sqlite_api.SQLITE_READ and table:
            tables.add(table)

    with f.stores.database.read() as db:
        generation, = db.execute("SELECT generation_id FROM projection_generations WHERE status='active'").fetchone()
        with authorizer(db, record):
            storage.recompute_generation(db, generation, materialize_graph=True)
        assert {'analysis_messages', 'analysis_metrics', 'analytics_projections', 'graph_partition_stats'} <= tables
        tables.update(row[0] for row in db.execute(
            "SELECT tbl_name FROM sqlite_master WHERE type='trigger' AND name GLOB 'generation_content_*'"))
    return tables


def assert_uncovered(changes, tables):
    written = {table for _, table, _ in changes}
    assert written <= ERASURE_WRITES
    # The erasure's progress is the one tracked table that no publication holds, and it raises the stamp.
    assert written & tables == {'nlp_erasure_state', 'generation_content_epoch'}


def proven(store):
    with store.database.read() as db:
        proof = store._active_analysis
        return proof is not None and proof[2] is not None and proof[2] == content_stamp(db)


@contextmanager
def generation_checks(monkeypatch):
    """Collect one entry for each check of a stored generation, True when it was given the proof to start from."""
    checks, verify = [], storage.recompute_generation

    def observe(*args, **kwargs):
        checks.append(bool(kwargs.get('analysis_parent')))
        return verify(*args, **kwargs)

    with monkeypatch.context() as change:
        change.setattr(storage, 'recompute_generation', observe)
        yield checks


def publish(f, monkeypatch):
    """Publish the present history and return the checks of the build.

    The result must equal an independent full rebuild, and its stored source bindings and acquisition
    coverage must equal the canonical rows."""
    with generation_checks(monkeypatch) as checks, monkeypatch.context() as change:
        # A receipt that expires on a slow computer would add a check.
        change.setattr(f.stores.projections._validation_receipts, 'clock', lambda: 0)
        assert f.pipeline.publish_candidate(f.pipeline.build_candidate(ACCOUNT)).changed
    artifact = f.stores.projections.get_artifact(ACCOUNT)
    cold_equal(f, artifact)
    _assert_bindings(f)
    return checks, artifact


def finish(service):
    for _ in range(96):
        if service.reconcile(ACCOUNT):
            return
    pytest.fail('erasure did not finish')


def removed_from(artifact, messages):
    text = repr((artifact.projection, artifact.nodes, artifact.edges))
    return not any(message_ref(ACCOUNT, CHATS[message], message) in text for message in messages)


@pytest.fixture
def analysed(env):
    x = env()
    with x.repository.database.transaction() as db:
        seed_coverage(db, ACCOUNT, sorted(set(CHATS.values())), x.now)
    process_findings(x)
    maintained(x, x.cut)
    x.f.pipeline.project_account(ACCOUNT)
    assert proven(x.f.stores.projections)
    return x, CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)


def test_erasure_writes_no_table_that_the_proof_covers(env, monkeypatch):
    x = env()
    store = x.f.stores.projections
    # Discovery stops at the first message, so the queue position names it.
    x.runner.reconcile(ACCOUNT, maximum=1)
    x.f.pipeline.project_account(ACCOUNT)
    tables = covered_tables(x.f)
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 1)
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
    written = set()

    def follow(*expected, during=None):
        """Finish the pending erasure and require the changes that tell its path."""
        erasure, _, service = resources(x.f)
        changes = recorded_changes(erasure)
        if during:
            service.max_steps = 4
            assert not service.reconcile(ACCOUNT)
            during()
        finish(service)
        assert changes >= set(expected)
        assert_uncovered(changes, tables)
        assert proven(store)
        written.update(table for _, table, _ in changes)

    receipt = ('update', 'nlp_erasure_state', 'receipt')
    retention.delete_message(ACCOUNT, 'a1')
    # The first record, then the message by key.
    follow(('insert', 'nlp_erasure_state', None), ('delete', 'nlp_sources', None),
           ('update', 'nlp_queue_positions', 'sweep'), receipt)
    process_findings(x)
    maintained(x, x.cut)
    retention.delete_message(ACCOUNT, 'a2')
    # The report withdraws the message under another publication id.
    follow(('delete', 'nlp_report_sources', None), ('delete', 'nlp_report_findings', None),
           ('update', 'nlp_report_state', 'publication_id'), receipt)
    process_findings(x)
    maintained(x, x.cut)
    retention.delete_conversation(ACCOUNT, 'chat-b')
    # A deleted conversation is scanned. The second one starts the scan again.
    follow(('update', 'nlp_sources', 'erasure_seen_epoch'), ('update', 'nlp_erasure_state', 'scan_epoch'),
           ('delete', 'nlp_queue_positions', None), receipt,
           during=lambda: retention.delete_conversation(ACCOUNT, 'chat-c'))
    process_findings(x)
    maintained(x, x.cut)
    retention.delete_all(ACCOUNT)
    follow(('delete', 'nlp_report_state', None), ('insert', 'nlp_epoch_ledger', None),
           ('delete', 'nlp_accounts', None), receipt)
    # The account has nothing left, so the record is written with its receipt.
    retention.delete_all(ACCOUNT)
    follow(receipt)
    assert written == ERASURE_WRITES


def one_message(x, retention, service, build):
    retention.delete_message(ACCOUNT, 'a1')
    finish(service)
    return {'a1'}


def expired_messages(x, retention, service, build):
    x.f.clock.now += timedelta(days=20, minutes=5)
    assert set(retention.enforce(ACCOUNT)) == {'a1', 'a3'}
    finish(service)
    return {'a1', 'a3'}


def one_chat(x, retention, service, build):
    retention.delete_conversation(ACCOUNT, 'chat-b')
    finish(service)
    return {message for message, chat in CHATS.items() if chat == 'chat-b'}


def one_participant(x, retention, service, build):
    retention.delete_participant(ACCOUNT, 'fan-2')
    finish(service)
    return {message for message, chat in CHATS.items() if chat == 'chat-b'}


def deleted_during_the_erasure(x, retention, service, build):
    retention.delete_conversation(ACCOUNT, 'chat-c')
    service.max_steps = 4
    assert not service.reconcile(ACCOUNT)
    retention.delete_message(ACCOUNT, 'a2')
    finish(service)
    return {'a2'} | {message for message, chat in CHATS.items() if chat == 'chat-c'}


def stopped_between_two_passes(x, retention, service, build):
    retention.delete_conversation(ACCOUNT, 'chat-c')
    service.max_steps = 4
    assert not service.reconcile(ACCOUNT)
    removed = {message for message, chat in CHATS.items() if chat == 'chat-c'}
    # The first part of the erasure is stored. This build finds the deletion, whatever the erasure has reached.
    build(removed)
    retention.delete_message(ACCOUNT, 'a3')
    finish(service)
    return {'a3'} | removed


def restored_history(x, retention, service, build):
    canonical = x.repository.database.path
    copy = canonical.with_name('copy.sqlite3')
    assert not canonical.with_name(canonical.name + '-wal').exists()
    shutil.copyfile(canonical, copy)
    target = retention.delete_message(ACCOUNT, 'a1')
    finish(service)
    assert not canonical.with_name(canonical.name + '-wal').exists()
    shutil.copyfile(copy, canonical)
    # The restored history has the first message again and deletes another one at the same revision.
    x.f.clock.now += timedelta(seconds=1)
    assert retention.delete_message(ACCOUNT, 'a3') == target
    finish(service)
    return {'a3'}


@pytest.mark.parametrize('removal', [one_message, expired_messages, one_chat, one_participant,
                                     deleted_during_the_erasure, stopped_between_two_passes, restored_history],
                         ids=lambda case: case.__name__)
def test_build_after_an_erasure_starts_from_the_proof(analysed, monkeypatch, removal):
    x, retention = analysed
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 1)
    tables = covered_tables(x.f)
    erasure, operations, service = resources(x.f)
    changes = recorded_changes(erasure)

    def build(removed):
        checks, artifact = publish(x.f, monkeypatch)
        assert checks == [True]
        assert removed_from(artifact, removed)
        assert not removed_from(artifact, {'a4'}) and not removed_from(artifact, {'d1'})

    removed = removal(x, retention, service, build)
    assert ACCOUNT not in operations.fenced_accounts()
    assert_uncovered(changes, tables)
    build(removed)


def test_build_after_an_account_erasure_holds_nothing(analysed, monkeypatch):
    x, retention = analysed
    _, _, service = resources(x.f)
    retention.delete_all(ACCOUNT)
    finish(service)
    assert proven(x.f.stores.projections)
    _, artifact = publish(x.f, monkeypatch)
    assert removed_from(artifact, CHATS)
    assert not artifact.projection.message_enrichments and not artifact.projection.conversation_metrics


# A conversation of 64 messages is edited in place, a shorter one is assembled again.
@pytest.mark.parametrize('size', [3, 64])
@pytest.mark.parametrize('scope', ['conversation', 'participant', 'account'])
def test_conversation_created_again_holds_no_removed_message(tmp_path, analytics_schema, monkeypatch, scope, size):
    f = make_fixture(tmp_path, conversations=2, messages=size, schema=analytics_schema)
    try:
        with f.repositories.database.transaction() as db:
            seed_coverage(db, ACCOUNT, ('chat-0', 'chat-1'), NOW)
        retention = CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now)
        retention.set_policy(ACCOUNT, 'finite', finite_horizon_days=365, creator_action_ref='enable-import')
        f.pipeline.project_account(ACCOUNT)
        if scope == 'conversation':
            retention.delete_conversation(ACCOUNT, 'chat-0')
        elif scope == 'participant':
            retention.delete_participant(ACCOUNT, 'synthetic-fan')
        else:
            retention.delete_all(ACCOUNT)
        _, _, service = resources(f)
        finish(service)
        assert proven(f.stores.projections)
        f.clock.now += timedelta(seconds=1)
        retention.import_message(
            ACCOUNT, action_ref='import', conversation={'chat_id': 'chat-0', 'platform_user_id': 'synthetic-fan'},
            message={'message_id': 'imported', 'chat_id': 'chat-0', 'sender_platform_user_id': 'synthetic-fan',
                     'text': 'Thanks pricing', 'sent_at': NOW.isoformat(), 'direction': 'inbound'})
        checks, artifact = publish(f, monkeypatch)
        assert checks == [True]
        kept = {message_ref(ACCOUNT, 'chat-0', 'imported')}
        if scope == 'conversation':
            kept |= {message_ref(ACCOUNT, 'chat-1', f'm-1-{n}') for n in range(size)}
        assert {item.message_ref for item in artifact.projection.message_enrichments} == kept
    finally:
        cleanup(f)


@pytest.fixture
def published(tmp_path, analytics_schema):
    f = make_fixture(tmp_path, schema=analytics_schema)
    f.pipeline.project_account(ACCOUNT)
    assert proven(f.stores.projections)
    yield f
    cleanup(f)


def another_write(f):
    with f.stores.database.transaction() as db:
        db.execute('UPDATE generation_content_epoch SET value=value+1')


def changed_schema(f):
    with f.stores.database.transaction() as db:
        db.execute('CREATE TABLE synthetic_change(value INTEGER)')


def replaced_file(f):
    database = f.stores.database
    copy = database.path.with_name('copy.sqlite3')
    with database.read() as db:
        db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    database.release_wal_anchor()
    assert database.open_connection_count(database.path) == 0
    apply_private_file_security(shutil.copyfile(database.path, copy))
    os.replace(copy, database.path)


@pytest.mark.parametrize('change', [another_write, changed_schema, replaced_file], ids=lambda case: case.__name__)
def test_erasure_does_not_renew_a_proof_that_no_longer_matched(published, monkeypatch, change):
    f = published
    store = f.stores.projections
    proof = store._active_analysis
    _, operations, service = resources(f)
    CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'm-0-0')
    change(f)
    finish(service)
    assert ACCOUNT not in operations.fenced_accounts()
    assert store._active_analysis is proof
    if change is not replaced_file:
        checks, _ = publish(f, monkeypatch)
        assert checks and not any(checks)


def test_erasure_refuses_a_missing_trigger_and_keeps_the_proof_as_it_was(published):
    f = published
    store = f.stores.projections
    proof = store._active_analysis
    _, _, service = resources(f)
    CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'm-0-0')
    # A transaction that starts with the reviewed triggers and ends without them hands nothing on.
    with store.proof_keeping_transaction() as db:
        db.execute('DROP TRIGGER generation_content_nlp_erasure_update')
    assert store._active_analysis is proof and not proven(store)
    with pytest.raises(ValueError, match='nlp_erasure_guards_invalid'):
        service.reconcile(ACCOUNT)
    assert store._active_analysis is proof and not proven(store)


def test_erasure_through_another_store_leaves_a_proof_behind(published, monkeypatch):
    from app.analytics.factory import create_analytics_stores

    f = published
    store = f.stores.projections
    proof = store._active_analysis
    with generation_checks(monkeypatch) as checks:
        reopened = create_analytics_stores(
            'sqlite', projections_path=store.database.path, activation=f.repositories.projection_activation,
            canonical_identity_reader=f.source.read_identity, retention_clock=lambda: f.clock.now).projections
    try:
        # A store that is opened again checks the publication in full and starts a proof of its own.
        assert checks == [False] and proven(reopened)
        CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'm-0-0')
        _, _, service = resources(f)
        service.reconcile_findings = FindingsErasure(f.source, reopened, clock=lambda: f.clock.now).step
        finish(service)
        assert proven(reopened)
        # Without that check the erasure has nothing to hand on and makes no proof.
        reopened._active_analysis = None
        with reopened.proof_keeping_transaction() as db:
            db.execute('UPDATE generation_content_epoch SET value=value+1')
        assert reopened._active_analysis is None
    finally:
        reopened.close()
    assert store._active_analysis is proof and not proven(store)
    checks, _ = publish(f, monkeypatch)
    assert checks and not any(checks)


def test_proof_is_handed_on_only_after_the_commit(published, monkeypatch):
    store = published.stores.projections
    proof = store._active_analysis

    def fail(connection):
        raise RuntimeError('commit failed')

    with monkeypatch.context() as fault:
        fault.setattr(_TrackedConnection, 'commit', fail)
        with pytest.raises(RuntimeError, match='commit failed'), store.proof_keeping_transaction() as db:
            db.execute('UPDATE generation_content_epoch SET value=value+1')
    assert store._active_analysis is proof and proven(store)
    # Another write now reaches the stamp that the failed transaction had.
    another_write(published)
    assert store._active_analysis is proof and not proven(store)


def test_a_write_right_after_the_commit_ends_the_proof(published, monkeypatch):
    store = published.stores.projections
    with store.proof_keeping_transaction() as db:
        db.execute('UPDATE generation_content_epoch SET value=value+1')
    assert proven(store)
    committed, writes = lifecycle_receipts.committed, []

    def follow(connection):
        if not writes:
            writes.append(1)
            another_write(published)
        return committed(connection)

    with monkeypatch.context() as change:
        change.setattr(lifecycle_receipts, 'committed', follow)
        with store.proof_keeping_transaction() as db:
            db.execute('UPDATE generation_content_epoch SET value=value+1')
    assert writes and not proven(store)


def test_a_newer_proof_is_not_replaced(published):
    store = published.stores.projections
    with store.proof_keeping_transaction() as db:
        db.execute('UPDATE generation_content_epoch SET value=value+1')
        newer = store._active_analysis = ('another-generation', *store._active_analysis[1:])
    assert store._active_analysis is newer


@pytest.mark.parametrize('matched', [True, False])
def test_collection_hands_on_only_a_proof_that_matched(published, matched):
    f = published
    store = f.stores.projections
    with f.repositories.database.transaction() as db:
        insert_message(db, 'chat-0', 'later', NOW, 4)
        advance(db)
    f.pipeline.project_account(ACCOUNT)
    if not matched:
        another_write(f)
    proof = store._active_analysis
    store.rollback_retention = 0
    assert store.collect_garbage(account_ref(ACCOUNT)) == 1
    assert proven(store) is matched and (store._active_analysis is proof) is not matched
