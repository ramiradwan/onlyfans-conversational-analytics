import asyncio
import json
from datetime import timedelta
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.api.endpoints.companion_session import ProtectedSocket
from app.core.config import settings
from app.core.trusted_extensions import STORE_EXTENSIONS
from app.onboarding.admission import AdmissionRefused, ScopedAdmissions, csrf_token
from app.onboarding.browser_routes import browser_router
from app.onboarding.browser_tasks import BrowserTasks
from app.onboarding.coordinator import DesktopOnboardingCoordinator
from app.onboarding.pairing import DesktopPairing
from app.onboarding.runtime import RuntimeActor, RuntimeSetupOwner
from app.persistence import auth, sqlite_api as sqlite3
from app.persistence.auth import RevocationKey, RevocationScopeType
from app.persistence.factory import create_canonical_repositories
from app.provisioning.events import events
from app.security.companion_pairing import CompanionPairingError, encode_pairing_id
from app.security.companion_pairing_proof import comparison_code
from app.security.companion_session_authority import CompanionSessionAuthority, CompanionSessionError
from app.security.hosted_grants import HostedGrantUnavailable
from app.transport.account_bound_manager import AccountBoundTransportManager
from test_companion_onboarding_progress import _bind, _config_applied
from test_companion_pairing_service import _agent_confirmation, contract as contract, grant_references as grant_references, local as local
from test_companion_session_authority import _hello
from test_desktop_coordinator import command

pytestmark = [pytest.mark.ci_tier("fast"), pytest.mark.windows_compat]
CHROME, EDGE = STORE_EXTENSIONS


@pytest.fixture
def setup(local):
    admissions = ScopedAdmissions(local.store, stage="runtime")
    tasks = BrowserTasks(admissions, extension_id="a" * 32)
    pairing = DesktopPairing(local.store, browser_tasks=tasks, service=local.service)
    owner = RuntimeSetupOwner(local.store, browser_tasks=tasks, activation=None, pairing=pairing)
    with local.store.database.transaction() as connection:
        connection.execute("INSERT INTO desktop_setup_journeys (journey_id,revision,created_at) VALUES (?,0,?)",
            (str(uuid4()), local.clock.now.timestamp()))
    native = admissions.consume(admissions.prepare_desktop(), role="desktop")
    coordinator = DesktopOnboardingCoordinator(admissions, owner)
    return SimpleNamespace(local=local, coordinator=coordinator, owner=owner, native=native,
        actor=RuntimeActor(lambda: local.store.build_runtime_policy(local.policy.identity)), tasks=tasks, pairing=pairing, admissions=admissions)


async def begin(setup):
    request = command(setup.coordinator.read(setup.native, actor=setup.actor), "browser.pair")
    await setup.coordinator.command(setup.native, request, actor=setup.actor)
    await setup.coordinator.drain()
    with setup.local.store.database.read() as connection:
        operation = dict(connection.execute("SELECT * FROM desktop_setup_operations WHERE operation_id=?", (request["operation_id"],)).fetchone())
    assert operation["state"] == "waiting"
    task = setup.tasks.current_native(setup.native)[0]
    code = setup.admissions.reissue_task_entry(setup.native.identifier, generation=setup.native.generation, task_id=task["task_id"])
    helper = setup.admissions.consume(code, role="browser_task")
    return operation, helper


def awaiting(setup, extension_id="a" * 32):
    service = setup.local.service
    claimed = service.claim(extension_id)
    service.offer(claimed, setup.local.request)
    window = service.persistence.window(claimed.pairing_id)
    service.confirm_agent(claimed.pairing_id, _agent_confirmation(setup.local, window))
    return window.pairing_id, {"comparison_code": comparison_code(window.pairing_digest)}


def apply_initial_configuration(setup, pairing_id):
    session = setup.local.service.persistence.session_authority(pairing_id).binding("configured-companion")
    assert setup.local.store.record_companion_configuration(session, current=lambda: True)
    assert not setup.local.store.record_companion_configuration(session, current=lambda: True)


@pytest.mark.asyncio
async def test_runtime_access_review_does_not_replace_or_confirm_waiting_pairing(setup):
    from test_desktop_browser_tasks import observation

    pairing, original = await begin(setup)
    tasks, admissions = setup.tasks, setup.admissions
    snapshot = setup.coordinator.read(setup.native, actor=setup.actor)
    review = command(snapshot, "browser.access")
    await setup.coordinator.command(setup.native, review, actor=setup.actor)
    await setup.coordinator.drain()
    access, = [task for task in tasks.current_native(setup.native) if task["purpose"] == "browser.access"]
    assert access["operation_id"] == review["operation_id"]

    def reopen(task_id):
        entry = admissions.reissue_task_entry(setup.native.identifier, generation=setup.native.generation, task_id=task_id)
        return admissions.consume(entry, role="browser_task")

    browser = reopen(access["task_id"])
    tasks.observe(browser, {**observation(browser), "creator_account_id": setup.local.account})
    with setup.local.store.database.read() as connection:
        operation = connection.execute("SELECT * FROM desktop_setup_operations WHERE operation_id=?",
            (review["operation_id"],)).fetchone()
    assert setup.owner.observe(operation).state == "completed"
    assert setup.pairing.observe(pairing) is None
    resumed = reopen(original.task_id)
    assert resumed.generation != original.generation
    pairing_id, code = awaiting(setup)
    assert setup.local.service.persistence.companion_pin(pairing_id) is None
    await setup.pairing.compare(resumed, pairing, code)
    assert setup.local.service.persistence.companion_pin(pairing_id).creator_account_id == setup.local.account


@pytest.mark.asyncio
async def test_real_pairing_commits_only_the_independent_code_for_this_operator_task(setup, monkeypatch):
    operation, helper = await begin(setup)
    pairing_id, code = awaiting(setup)
    assert setup.pairing.observe(operation) is None
    assert setup.local.service.persistence.companion_pin(pairing_id) is None
    payload = setup.tasks.attachment(setup.admissions.task(helper.identifier, generation=helper.generation))
    assert "comparison_code" not in json.dumps(payload)
    await setup.pairing.compare(helper, operation, code)
    pin = setup.local.service.persistence.companion_pin(pairing_id)
    assert pin.creator_account_id == setup.local.account
    # A committed comparison survives both the missing response and its request
    # authority being discarded during a Brain restart.
    restored = DesktopPairing(setup.local.store, browser_tasks=setup.tasks, service=setup.local.service)
    setup.owner.pairing = restored
    assert restored.observe(operation) is None
    assert not setup.coordinator.read(setup.native, actor=setup.actor)["local_ready"]
    await restored.compare(helper, operation, code)
    # The live transport can finish local setup even without a hosted progress reporter.
    store = setup.local.store
    monkeypatch.setattr(settings, "auth_database_path", str(store.database.path))
    # The signed contract vectors and both configuration resolvers share the fixture clock.
    monkeypatch.setattr("app.transport.manager.utc_now", store._now)
    monkeypatch.setattr("app.transport.account_bound_manager.datetime", SimpleNamespace(now=lambda _zone: store._now()))
    manager = AccountBoundTransportManager(create_canonical_repositories(), onboarding_progress=None)
    authority = CompanionSessionAuthority(store)
    snapshot = authority.prepare(pairing_id)
    session = authority.authorize(snapshot)
    with pytest.raises(CompanionSessionError):
        session.record_initial_configuration()
    _hello((setup.local, authority, snapshot, session))
    socket = ProtectedSocket(SimpleNamespace(authority=session, websocket=SimpleNamespace(client=None)))
    lease = await _bind(manager, socket, session.binding)
    required = manager.required_config_document(session.binding.creator_account_id)
    await manager.record_config_applied(lease, _config_applied(lease, required.config_revision, required.digest, 'degraded'))
    assert restored.observe(operation) is None
    await manager.record_config_applied(lease, _config_applied(lease, required.config_revision, required.digest))
    assert not session.record_initial_configuration()
    await setup.coordinator.reconcile(setup.native, operation["operation_id"])
    await setup.coordinator.drain()
    assert setup.coordinator.receipt(setup.native, operation["operation_id"])["state"] == "completed"
    snapshot = setup.coordinator.read(setup.native, actor=setup.actor)
    assert snapshot["local_ready"]
    with setup.local.store.database.read() as connection:
        row = connection.execute("SELECT companion_confirmation_method FROM agent_pairings WHERE pairing_id=?", (encode_pairing_id(pairing_id),)).fetchone()
        assert row["companion_confirmation_method"] == "browser_verified"


@pytest.mark.asyncio
async def test_ready_desktop_can_pair_a_second_browser_without_replacing_the_first(setup, monkeypatch):
    from test_desktop_browser_tasks import observation

    browser = SimpleNamespace(task_id=str(uuid4()), journey_id=str(uuid4()), generation=str(uuid4()))
    observed = {**observation(browser), "extension_id": CHROME, "creator_account_id": setup.local.account}
    monkeypatch.setattr(setup.tasks, "read", lambda *_, **__: observed)
    monkeypatch.setattr(setup.tasks, "progress", lambda *_: observed)
    operation, helper = await begin(setup)
    first, code = awaiting(setup, CHROME)
    await setup.pairing.compare(helper, operation, code)
    apply_initial_configuration(setup, first)
    await setup.coordinator.reconcile(setup.native, operation["operation_id"], actor=setup.actor)
    await setup.coordinator.drain()

    snapshot = setup.coordinator.read(setup.native, actor=setup.actor)
    assert snapshot["local_ready"] and snapshot["next_task"] == "complete"
    assert "browser.pair" not in setup.coordinator.read(setup.native)["allowed_actions"]
    assert "browser.pair" in snapshot["allowed_actions"]
    second_operation, second_helper = await begin(setup)
    pending = setup.coordinator.read(setup.native, actor=setup.actor)
    assert pending["local_ready"] and "browser.pair" not in pending["allowed_actions"]
    attachment = setup.tasks.attachment(second_operation)
    assert attachment["participant"] is None and attachment["creator_account_id"] == setup.local.account
    choices, browser = setup.tasks.extensions(second_operation["operation_id"], "browser.pairing-confirmation")
    assert browser is None and {CHROME, EDGE} <= choices.keys()
    review = command(pending, "browser.access")
    await setup.coordinator.command(setup.native, review, actor=setup.actor)
    await setup.coordinator.drain()
    assert setup.tasks.extensions(review["operation_id"], "browser.access") == (choices, None)
    setup.local.request = {**setup.local.request, "agent_installation_id": str(uuid4())}
    second, code = awaiting(setup, EDGE)
    await setup.pairing.compare(second_helper, second_operation, code)
    apply_initial_configuration(setup, second)
    persistence = setup.local.service.persistence
    assert persistence.session_authority(first).pin.extension_id == CHROME
    assert persistence.session_authority(second).pin.extension_id == EDGE


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded,offered", [(CHROME, EDGE), (EDGE, CHROME), (EDGE, EDGE)])
async def test_setup_pairs_only_the_extension_it_recorded(setup, monkeypatch, recorded, offered):
    from test_desktop_browser_tasks import observation

    browser = SimpleNamespace(task_id=str(uuid4()), journey_id=str(uuid4()), generation=str(uuid4()))
    observed = {**observation(browser), "extension_id": recorded, "creator_account_id": setup.local.account}
    monkeypatch.setattr(setup.tasks, "read", lambda *_: observed)
    operation, helper = await begin(setup)
    pairing_id, code = awaiting(setup, offered)
    persistence = setup.local.service.persistence
    if offered != recorded:
        with pytest.raises(AdmissionRefused, match="browser_scope_changed"):
            await setup.pairing.compare(helper, operation, code)
        assert persistence.companion_pin(pairing_id) is None
        return
    await setup.pairing.compare(helper, operation, code)
    assert persistence.companion_pin(pairing_id).extension_id == recorded
    with pytest.raises(sqlite3.IntegrityError, match="extension is immutable"):
        with setup.local.store.database.transaction() as connection:
            connection.execute("UPDATE agent_pairings SET extension_id=?", ("a" * 32,))


@pytest.mark.asyncio
async def test_restart_requires_fresh_operator_then_recovers_the_same_pairing_window(setup):
    operation, helper = await begin(setup)
    pairing_id, code = awaiting(setup)
    original = setup.local.service.persistence.window(pairing_id)
    restored = DesktopPairing(setup.local.store, browser_tasks=setup.tasks, service=setup.local.service)
    setup.owner.pairing = restored
    await setup.coordinator.reconcile(setup.native, operation["operation_id"])
    await setup.coordinator.drain()
    with pytest.raises(AdmissionRefused):
        await restored.compare(helper, operation, code)
    await setup.coordinator.reconcile(setup.native, operation["operation_id"], actor=setup.actor)
    await setup.coordinator.drain()
    assert setup.local.service.persistence.window(pairing_id) == original
    await restored.compare(helper, operation, code)
    assert restored.observe(operation) is None
    apply_initial_configuration(setup, pairing_id)
    assert restored.observe(operation).state == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("echo_at_deadline", [False, True])
async def test_interrupted_extension_can_retry_without_disconnecting_a_confirmed_pin(setup, echo_at_deadline):
    operation, helper = await begin(setup)
    original_id, code = awaiting(setup)
    await setup.pairing.compare(helper, operation, code)
    assert setup.pairing.observe(operation) is None
    deadline = setup.owner.confirmation_deadline(operation)
    assert deadline == setup.local.clock.now.timestamp() + 300
    setup.local.clock.now += timedelta(seconds=300)
    if echo_at_deadline:
        apply_initial_configuration(setup, original_id)
        assert setup.pairing.observe(operation).reason == "operation_expired"
        return
    await setup.coordinator.reconcile(setup.native, operation["operation_id"], actor=setup.actor)
    await setup.coordinator.drain()
    assert setup.coordinator.receipt(setup.native, operation["operation_id"])["reason"] == "operation_expired"
    assert not setup.coordinator.read(setup.native, actor=setup.actor)["local_ready"]
    retry, next_helper = await begin(setup)
    next_id, next_code = awaiting(setup)
    assert next_id != original_id
    await setup.pairing.compare(next_helper, retry, next_code)
    apply_initial_configuration(setup, next_id)
    assert setup.pairing.observe(retry).state == "completed"


@pytest.mark.asyncio
async def test_lost_open_reply_recovers_once_without_renewing_keys_or_expiry(setup, monkeypatch):
    original_open = setup.local.service.open
    def lost_reply(*args, **kwargs):
        original_open(*args, **kwargs)
        raise OSError("synthetic lost reply")
    monkeypatch.setattr(setup.local.service, "open", lost_reply)
    request = command(setup.coordinator.read(setup.native, actor=setup.actor), "browser.pair")
    await setup.coordinator.command(setup.native, request, actor=setup.actor)
    await setup.coordinator.drain()
    assert setup.coordinator.receipt(setup.native, request["operation_id"])["state"] == "outcome_unknown"
    row = setup.pairing._row(request["operation_id"])
    original = setup.local.service.persistence.window(row["pairing_id"])
    setup.local.clock.now += timedelta(seconds=30)
    monkeypatch.setattr(setup.local.service, "open", original_open)
    await setup.coordinator.reconcile(setup.native, request["operation_id"], actor=setup.actor)
    await setup.coordinator.drain()
    assert setup.coordinator.receipt(setup.native, request["operation_id"])["state"] == "waiting"
    assert setup.local.service.persistence.window(row["pairing_id"]) == original
    assert setup.tasks.current_native(setup.native)[0]["expires_at"] == row["expires_at"]


@pytest.mark.asyncio
async def test_mismatched_code_ends_the_exact_attempt_without_a_retry_window(setup):
    operation, helper = await begin(setup)
    pairing_id, code = awaiting(setup)
    wrong = "000000" if code["comparison_code"] != "000000" else "111111"
    with pytest.raises(CompanionPairingError, match="pairing_proof_refused"):
        await setup.pairing.compare(helper, operation, {"comparison_code": wrong})
    assert setup.local.service.persistence.companion_pin(pairing_id) is None
    assert setup.pairing.observe(operation).state == "refused"
    await setup.coordinator.reconcile(setup.native, operation["operation_id"], actor=setup.actor)
    await setup.coordinator.drain()
    with setup.local.store.database.read() as connection:
        assert connection.execute("SELECT count(*) FROM companion_pairing_windows").fetchone()[0] == 1
    assert setup.local.service.persistence.window(pairing_id).state.value == "declined"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["task", "account", "deadline", "shape"])
async def test_stale_or_revoked_pairing_comparisons_cannot_commit(setup, change):
    operation, helper = await begin(setup)
    pairing_id, code = awaiting(setup)
    if change == "task":
        setup.admissions.reissue_task_entry(setup.native.identifier, generation=setup.native.generation, task_id=helper.task_id)
    elif change == "account":
        setup.local.store.revoke(RevocationKey(RevocationScopeType.CREATOR_ACCOUNT, setup.local.account))
    elif change == "deadline":
        setup.local.clock.now += timedelta(seconds=301)
    else:
        code["pairing_id"] = "a browser cannot choose the pairing window"
    with pytest.raises((AdmissionRefused, HostedGrantUnavailable, CompanionPairingError)):
        await setup.pairing.compare(helper, operation, code)
    if change == "deadline":
        assert setup.pairing.observe(operation).reason == "operation_expired"
    assert setup.local.service.persistence.companion_pin(pairing_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("matches", [True, False])
async def test_replacement_fences_the_comparison_inside_its_mutation_transaction(setup, monkeypatch, matches):
    operation, helper = await begin(setup)
    pairing_id, code = awaiting(setup)
    persistence = setup.local.service.persistence
    name = "confirm_and_admit" if matches else "cancel_authorized_window"
    original = getattr(persistence, name)
    def replaced(*args, **kwargs):
        setup.admissions.reissue_task_entry(setup.native.identifier, generation=setup.native.generation, task_id=helper.task_id)
        return original(*args, **kwargs)
    monkeypatch.setattr(persistence, name, replaced)
    if not matches:
        code["comparison_code"] = "000000" if code["comparison_code"] != "000000" else "111111"
    with pytest.raises(AdmissionRefused):
        await setup.pairing.compare(helper, operation, code)
    assert persistence.companion_pin(pairing_id) is None
    assert persistence.window(pairing_id).state.value == "awaiting_confirmation"


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_early_port_code_waits_for_the_agent_proof_commit_and_stops_on_shutdown(setup, stop):
    operation, helper = await begin(setup)
    service = setup.local.service
    claimed = service.claim("a" * 32)
    service.offer(claimed, setup.local.request)
    offered = service.persistence.window(claimed.pairing_id)
    value = {"comparison_code": comparison_code(offered.pairing_digest)}
    waiting = asyncio.create_task(setup.pairing.compare(helper, operation, value))
    await asyncio.sleep(0)
    assert not waiting.done()
    assert service.persistence.companion_pin(claimed.pairing_id) is None
    with pytest.raises(AdmissionRefused, match="comparison_pending"):
        await setup.pairing.compare(helper, operation, value)
    if stop:
        await setup.pairing.stop()
        with pytest.raises(AdmissionRefused):
            await waiting
        assert service.persistence.companion_pin(claimed.pairing_id) is None
    else:
        service.confirm_agent(claimed.pairing_id, _agent_confirmation(setup.local, offered))
        events.publish()
        await waiting
        assert service.persistence.companion_pin(claimed.pairing_id) is not None
    assert not setup.pairing._comparisons


@pytest.mark.asyncio
async def test_browser_route_requires_admission_and_csrf_and_returns_no_brain_code(setup):
    operation, helper = await begin(setup)
    pairing_id, code = awaiting(setup)
    app = FastAPI()
    app.include_router(browser_router(setup.coordinator, setup.tasks, None, pairing=setup.pairing))
    headers = {"Origin": "http://bridge.localhost:17871", "X-Desktop-Generation": helper.generation,
        "X-Desktop-CSRF": csrf_token(helper.identifier), "Cookie": "__Host-browser_task=" + helper.identifier}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bridge.localhost:17871") as client:
        rejected = await client.post("/api/v1/browser-tasks/pairing", json=code, headers={**headers, "X-Desktop-CSRF": "wrong"})
        assert rejected.status_code == 403
        assert setup.local.service.persistence.companion_pin(pairing_id) is None
        response = await client.post("/api/v1/browser-tasks/pairing", json=code, headers=headers)
    assert response.status_code == 202 and response.json() == {"state": "checking"}
    assert response.headers["Cache-Control"] == "no-store"
    assert code["comparison_code"] not in response.text
    await setup.coordinator.drain()
    assert setup.coordinator.receipt(setup.native, operation["operation_id"])["state"] == "waiting"
    apply_initial_configuration(setup, pairing_id)
    await setup.coordinator.reconcile(setup.native, operation["operation_id"])
    await setup.coordinator.drain()
    assert setup.coordinator.receipt(setup.native, operation["operation_id"])["state"] == "completed"


@pytest.mark.parametrize(('confirmation', 'other_revocation', 'ready'), [
    ('099999', None, True),
    ('100900', None, False),
    ('099999', '100200', False),
    ('099999', '099999', True),
])
def test_upgrade_matches_whole_millisecond_to_one_pin(tmp_path, confirmation, other_revocation, ready):
    catalog = Path(auth.__file__).with_name('auth_sql')
    previous = tmp_path / 'version54'
    previous.mkdir()
    for source in catalog.glob('*.sql'):
        if int(source.name[:4]) <= 54:
            copyfile(source, previous / source.name)
    path = tmp_path / 'auth.sqlite3'
    old = auth.SQLiteAuthenticationStore(path, migrations_dir=previous)
    prefix = '2026-03-15T10:00:00.'
    with old.database.transaction() as connection:
        for key, confirmed, revoked in [('active', confirmation, None), ('old', '000000', other_revocation)]:
            if key == 'old' and revoked is None:
                continue
            connection.execute(
                'INSERT INTO agent_pairings (pairing_id,key_id,principal_id,creator_account_id,agent_installation_id,'
                'external_issuer,external_subject,installation_id,public_key,key_fingerprint,created_at,confirmed_at,'
                'revoked_at,companion_confirmation_method) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (key, key, 'agent', 'creator', key, 'issuer', 'subject', 'install', b'key', 'fingerprint',
                 prefix + '000000+00:00', prefix + confirmed + '+00:00',
                 None if revoked is None else prefix + revoked + '+00:00', 'browser_verified'),
            )
        connection.execute(
            'INSERT INTO onboarding_progress_outbox (milestone,event_id,occurred_at,onboarding_transaction_id,'
            'organization_id,installation_id,correlation_id,next_attempt_at) VALUES (?,?,?,?,?,?,?,?)',
            ('first-capture-ready', 'event', prefix + '100Z', 'transaction', 'org', 'install', 'request', prefix + '100Z'),
        )
    current = auth.SQLiteAuthenticationStore(path)
    with current.database.read() as connection:
        stamp = connection.execute("SELECT first_configuration_at FROM agent_pairings WHERE pairing_id='active'").fetchone()[0]
    assert stamp == (prefix + '100999+00:00' if ready else None)
