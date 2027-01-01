"""What a sign-in, a connection of the extension and a renewed grant leave behind ends when nothing needs it any more."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields, replace
from datetime import datetime, timedelta, timezone
import hashlib
import inspect
import json
import re
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import Depends
from fastapi.testclient import TestClient

from app.api import security as api_security
from app.core.config import settings
from app.nlp import preparation
from app.persistence import auth, sqlite_api as sqlite3
from app.persistence.auth import (
    _OLDER_IN_LINE, AuthenticationStateError, BridgeSessionIssue, ClaimSubmission, InstallationKeyReservation, ProvisioningCandidate,
    ProvisioningCandidateState, RevocationKey, RevocationScopeType, SavedDataOwner, SQLiteAuthenticationStore, TicketBinding,
    TicketIssue, TicketPurpose, VerifiedGrantReference, WebAuthnChallengeBinding, WebAuthnCredential,
)
from app.persistence.authoritative_backup import create_authoritative_backup, restore_authoritative_backup
from app.persistence.backup import SQLiteBackupError
from app.persistence.installation_continuation import InstallationContinuationStore
from app.persistence.text_analysis_delivery_audit import _identity
from app.provisioning.binding_acquisition import BindingAcquisitionStatus, acquire_creator_account_binding
from app.security.grant_refresh import GrantRefreshLifecycle
from app.security.grant_types import ACCOUNT_AUTHORITY_GRANT_TYPES
from app.security.hosted_grants import GrantVerificationRefused, HostedGrantClient
from app.security.initial_handoff import PROFILE
from app.security.runtime_policy import RuntimeAuthorizationDenied
from app.security.text_analysis_contract import TextAnalysisSchemas
from app.security.webauthn import WebAuthnAuthorityPort, WebAuthnService
from tests.test_auth_store import MutableClock
from tests.test_authoritative_backup import offline
from tests.test_authoritative_pair import make_pair
from tests.test_companion_pairing_proof import contract, grant_references
from tests.test_companion_pairing_service import _agent_confirmation, _awaiting, local
from tests.test_companion_session_authority import _authenticate, _sign, admitted
from tests.test_hosted_grants import (
    _ACCOUNT_ID, RefreshClock, StoredClaimTransport, _association, _b64url, _canonical, _client, _installation_key_reference,
    _json_response, _payload, _refresh_clock, _respond_with_replacement, _signed_denial, _token, bundle, claim, device,
)
from tests.test_installation_continuation_owner import CONTEXT, EPOCH
from tests.test_installed_text_analysis import delivery, envelope, registered
from tests.test_lost_enrollment_evidence import case as first_setup, lost_enrollment_seed
from tests.test_onboarding_enrollment_runtime import _HandoffFixture, _enrollment_worker
from tests.test_webauthn_routes import (
    ACCOUNT_ID, CREDENTIAL_ID, INSTALLATION_ID, INSTALLATION_KEY_ID, INSTALLATION_KEY_JKT, INSTANT, ISSUER, ORIGIN,
    PRINCIPAL_ID, RP_ID, SUBJECT, _application, _authentication_payload, _policy, _register_public_key, _seeded_store,
)
from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = [pytest.mark.ci_tier('integration')]

CHALLENGE = WebAuthnChallengeBinding(PRINCIPAL_ID, CREDENTIAL_ID, RP_ID, ORIGIN)
SESSION = timedelta(hours=8)


def prepared(path):
    clock = MutableClock(INSTANT)
    _seeded_store(path, INSTANT)
    store = SQLiteAuthenticationStore(path, clock=clock)
    store.clock, store.key = clock, ec.generate_private_key(ec.SECP256R1())
    _register_public_key(store, store.key)
    for kind in ACCOUNT_AUTHORITY_GRANT_TYPES:
        renew(store, kind)
    return store


@pytest.fixture
def store(tmp_path):
    return prepared(tmp_path / "auth.sqlite3")


def count(store, table, where="1"):
    with store.database.read() as db:
        return db.execute(f"SELECT count(*) FROM {table} WHERE {where}").fetchone()[0]


def grants(store, kind, *, subject=SUBJECT, revoked=False):
    return [grant for grant in store.verified_grants(include_revoked=revoked)
            if (grant.grant_type, grant.subject) == (kind, subject)]


def signed(store, previous, **changes):
    """A grant of the same line that is signed now."""
    now = store._now()
    name = f"{previous.grant_type}-{now.isoformat()}"
    return replace(previous, reference_id=name, grant_identifier=name, valid_from=now, verified_at=now,
                   grant_digest=hashlib.sha256(name.encode()).hexdigest(), compact_jws=None,
                   expires_at=now + timedelta(days=3650), **changes)


def renew(store, kind, *, previous=None, **changes):
    previous = previous or grants(store, kind)[-1]
    grant = signed(store, previous, **changes)
    store.replace_verified_grant(previous.reference_id, grant)
    return grant


def withdraw(store, grant):
    store.revoke(RevocationKey(RevocationScopeType.VERIFIED_GRANT, grant.reference_id), reason="withdrawn")


def sign_in(store):
    challenge = store.issue_webauthn_challenge(CHALLENGE, expires_at=store.clock.value + timedelta(minutes=5))
    assert store.consume_webauthn_challenge(challenge.value, CHALLENGE)
    return open_session(store)


def open_session(store, *, credential=CREDENTIAL_ID, principal=PRINCIPAL_ID, account=ACCOUNT_ID, role="creator", proofs=None, extra=()):
    proofs = proofs or [grants(store, kind)[-1].reference_id for kind in ACCOUNT_AUTHORITY_GRANT_TYPES]
    return store.issue_bridge_session(BridgeSessionIssue(
        credential_id=credential, principal_id=principal, creator_account_id=account, role=role,
        expires_at=store.clock.value + SESSION, grant_reference_ids=(*proofs, *extra)))


def take_ticket(store, session):
    """What an open page does before it connects. Returns the ticket's value and what it is presented with."""
    identity = session.policy.identity
    ticket = store.issue_ticket(TicketIssue(
        TicketPurpose.BRIDGE_WEBSOCKET, identity.principal_id, identity.role, identity.creator_account_id,
        store._now() + timedelta(minutes=2), parent_session_id=session.session_id, expected_bridge_session_id=session.session_id))
    return ticket.value, TicketBinding(TicketPurpose.BRIDGE_WEBSOCKET, identity.creator_account_id, identity.role,
                                       expected_bridge_session_id=session.session_id)


def operator_session(local):
    return local.store.issue_bridge_session(BridgeSessionIssue(
        credential_id="operator-credential", principal_id="operator", creator_account_id=local.account, role="operator",
        expires_at=local.clock.now + timedelta(minutes=10),
        grant_reference_ids=tuple(grant.reference_id for grant in local.store.verified_grants())))


def owner_answers(store):
    """Who owns the saved data, whom a delivery of the text analysis belongs to, and whether account access lapsed."""
    with store.database.read() as db:
        try:
            delivered_to = _identity(db, dict(principal_id=PRINCIPAL_ID, creator_account_id=ACCOUNT_ID), INSTALLATION_ID)
        except RuntimeAuthorizationDenied:
            delivered_to = None
        return store.saved_data_owner(db), delivered_to, store.lapsed_account_authority(db)


def everything(store):
    """Every row of the access records."""
    with store.database.read() as db:
        return {table: {tuple(row) for row in db.execute(f"SELECT * FROM {table}")} for table in (
            "auth_challenges", "runtime_tickets", "runtime_ticket_grants", "bridge_sessions", "bridge_session_grants",
            "verified_grant_references", "hosted_grant_tombstones", "auth_revocation_bindings", "auth_revocation_state",
            "authorization_epoch")}


def bound_without_object(store):
    return count(store, "auth_revocation_bindings", """object_id NOT IN (SELECT challenge_id FROM auth_challenges
        UNION SELECT ticket_id FROM runtime_tickets UNION SELECT session_id FROM bridge_sessions)""")


def connect(admitted):
    local, authority, snapshot, _ = admitted
    handle = authority.authorize(authority.prepare(snapshot.pin.pairing_id))
    account, agent = snapshot.pin.creator_account_id, snapshot.pin.agent_installation_id
    ticket = _authenticate((local, authority, snapshot, handle))["auth_ticket"]
    return handle, ticket, handle.accept_hello(ticket, account, agent)[3]


def test_a_connection_of_the_extension_clears_the_expired_ones(admitted):
    local = admitted[0]
    for _ in range(4):
        handle, _, _ = connect(admitted)
        handle.close()
        local.clock.now += timedelta(minutes=15)
    connect(admitted)
    assert [count(local.store, table) for table in ("auth_challenges", "runtime_tickets", "runtime_ticket_grants")] == [1, 3, 6]
    assert bound_without_object(local.store) == 0


def test_a_newer_connection_leaves_an_open_one_alone(admitted):
    local, authority, snapshot, _ = admitted
    open_since, _, config = connect(admitted)
    presented = (config, snapshot.pin.creator_account_id, snapshot.pin.agent_installation_id)
    open_since.validate_config(*presented)
    for _ in range(3):
        local.clock.now += timedelta(minutes=4)
        connect(admitted)[0].close()
        open_since.validate_config(*presented)
        assert open_since.current_policy().identity.role == "agent"
    assert count(local.store, "runtime_tickets") == 3


@pytest.mark.parametrize("used", [True, False])
def test_an_expired_ticket_stays_refused_when_the_clock_goes_back(admitted, used):
    local, _, snapshot, _ = admitted
    handle = admitted[1].authorize(snapshot)
    start = local.clock.now
    challenge = handle.challenge()
    signature = _sign(local, snapshot, challenge)
    ticket = handle.authenticate(challenge["challenge_id"], signature)["auth_ticket"]
    binding = TicketBinding(TicketPurpose.AGENT_WEBSOCKET, local.account, "agent",
                            expected_agent_installation_id=snapshot.pin.agent_installation_id)
    if used:
        assert local.store.consume_companion_ticket(handle.binding, ticket, binding)
    connect(admitted)
    assert count(local.store, "runtime_tickets") == 4, "a ticket stays until it expires"
    if used:
        assert local.store.consume_companion_ticket(handle.binding, ticket, binding) is None
    local.clock.now = start + timedelta(minutes=5)
    connect(admitted)
    assert count(local.store, "runtime_tickets") == 3
    local.clock.now = start
    assert local.store.consume_companion_ticket(handle.binding, ticket, binding) is None


@pytest.mark.parametrize("used", [True, False])
def test_an_expired_challenge_stays_refused_when_the_clock_goes_back(store, used):
    challenge = store.issue_webauthn_challenge(CHALLENGE, expires_at=INSTANT + timedelta(minutes=5))
    if used:
        assert store.consume_webauthn_challenge(challenge.value, CHALLENGE)
    sign_in(store)
    assert count(store, "auth_challenges") == 2, "a challenge stays until it expires"
    store.clock.value += timedelta(minutes=6)
    sign_in(store)
    assert count(store, "auth_challenges") == 1
    store.clock.value = INSTANT
    assert store.consume_webauthn_challenge(challenge.value, CHALLENGE) is None


def test_ended_sessions_leave_one_proof_of_the_owner(store):
    ended = []
    for _ in range(5):
        ended.append(sign_in(store))
        store.clock.value += timedelta(hours=9)
    before = owner_answers(store)
    assert before[0].credential_id == CREDENTIAL_ID
    current = sign_in(store)
    assert owner_answers(store) == before
    assert count(store, "bridge_sessions") == 1
    assert count(store, "bridge_session_grants") == 3
    assert count(store, "auth_revocation_state", "scope_type='bridge_session'") == 1
    assert bound_without_object(store) == 0
    store.clock.value += timedelta(hours=9)
    assert owner_answers(store) == before
    store.clock.value = INSTANT + timedelta(hours=1)
    assert not any(store.read_bridge_session(session.session_value) for session in ended)
    assert store.latest_session_change(PRINCIPAL_ID)[1] is None
    assert not store.scope_is_revoked(RevocationKey(RevocationScopeType.BRIDGE_SESSION, current.session_id))


def test_an_installed_text_analysis_delivery_keeps_the_sign_in_that_proves_it(tmp_path, monkeypatch):
    with registered(tmp_path, TextAnalysisSchemas()) as (owner, identity, signers):
        pair, store = owner.pair_owner, identity.auth
        monkeypatch.setattr(preparation, "load_preparation_release", lambda: SimpleNamespace(execution=owner.release))
        signed_release, payload = envelope(owner.release, signers["release"])
        with pair.auth_database.transaction() as db:
            db.execute("INSERT INTO text_analysis_release_identities VALUES (?, ?)", (owner.release.desktop_sha256, signed_release))
        policy = store.read_bridge_session(identity.session.session_value).policy
        owner.adopt(policy, **delivery("license", owner, identity, signers, payload["release_identity"]))
        before = pair.establish()
        who = policy.identity
        for _ in range(3):
            identity.clock.now += timedelta(minutes=11)
            store.issue_bridge_session(BridgeSessionIssue(
                f"identity-credential-{who.principal_id}", who.principal_id, who.creator_account_id, who.role,
                identity.clock.now + timedelta(minutes=10), tuple(grant.reference_id for grant in identity.grants)))
        assert count(store, "bridge_sessions") == 1
        assert pair.establish() == before
        with store.database.transaction() as db:
            db.execute("DELETE FROM bridge_session_grants")
        with pytest.raises(RuntimeAuthorizationDenied):
            pair.establish()


def test_a_second_browser_leaves_the_open_session_of_the_first(store):
    ended = sign_in(store)
    store.clock.value += timedelta(hours=5)
    first = sign_in(store)
    store.clock.value += timedelta(hours=4)
    second = sign_in(store)
    assert store.read_bridge_session(first.session_value) and store.read_bridge_session(second.session_value)
    assert store.read_bridge_session(ended.session_value) is None
    assert count(store, "bridge_sessions") == 2


@pytest.mark.parametrize("session,claims,own_claims", [
    pytest.param(dict(credential="credential-2", principal="principal-2"),
                 dict.fromkeys(ACCOUNT_AUTHORITY_GRANT_TYPES, dict(subject="subject-2")), {}, id="person"),
    pytest.param(dict(credential="credential-2"),
                 dict.fromkeys(ACCOUNT_AUTHORITY_GRANT_TYPES, dict(installation_id="installation-2")), {}, id="passkey"),
    pytest.param(dict(account="account-2"), dict(creator_account_binding=dict(creator_account_id="account-2")), {}, id="account"),
    pytest.param(dict(role="operator"), {}, {}, id="role"),
    pytest.param({}, dict.fromkeys(ACCOUNT_AUTHORITY_GRANT_TYPES, dict(installation_key_id="key-2", installation_key_jkt="key-2")), {}, id="key"),
    pytest.param({}, dict(membership_snapshot=dict(allowed_creator_account_ids=("account-2",))), {}, id="accounts of the member"),
    pytest.param({}, dict(creator_account_binding=dict(organization_id="organization-2")), {}, id="organization"),
    pytest.param({}, dict(creator_account_binding=dict(organization_id="organization-2")),
                 dict(installation_grant=dict(organization_id="organization-2")), id="kind of grant"),
])
def test_a_sign_in_leaves_the_proof_of_another_one(store, session, claims, own_claims):
    """Sign-ins that differ in one thing take turns. What both prove about the owner of the saved data stays as it was."""
    first = [grants(store, kind)[-1] for kind in ACCOUNT_AUTHORITY_GRANT_TYPES]

    def record(number, changes):
        for grant in first:
            name = f"{number}-{grant.grant_type}"
            store.record_verified_grant(replace(
                grant, reference_id=name, grant_identifier=name, verified_at=INSTANT - timedelta(seconds=number),
                grant_digest=hashlib.sha256(name.encode()).hexdigest(), **changes.get(grant.grant_type, {})))
            yield name

    own, other = [*record(1, own_claims)], [*record(2, claims)]
    if "credential" in session:
        proved = claims["installation_grant"]
        store.register_webauthn_credential(WebAuthnCredential(
            credential_id="credential-2", principal_id=session.get("principal", PRINCIPAL_ID), external_issuer=ISSUER,
            external_subject=proved.get("subject", SUBJECT), installation_id=proved.get("installation_id", INSTALLATION_ID),
            public_key=b"fixture-key", signature_count=0, enrolled_at=INSTANT))
    answers = []
    for _ in range(4):
        open_session(store, proofs=other, **session)
        open_session(store, proofs=own)
        answers.append(owner_answers(store))
        store.clock.value += timedelta(hours=9)
    open_session(store, proofs=other, **session)
    assert count(store, "bridge_sessions") == 2
    assert {*map(str, answers), str(owner_answers(store))} == {str(answers[0])}


@pytest.mark.parametrize("wide_first", [True, False])
def test_a_session_with_two_approvals_neither_ends_nor_hides_a_proof(store, wide_first):
    """One session holds the approvals of two organizations. It proves no owner by itself, and without it there would be one."""
    kind = "creator_account_binding"
    first = grants(store, kind)[-1]
    store.clock.value += timedelta(seconds=1)
    second = replace(signed(store, first), organization_id="organization-2")
    store.record_verified_grant(second)
    store.clock.value += timedelta(seconds=1)
    renew(store, kind, previous=first)
    for wide in (wide_first, not wide_first):
        open_session(store, extra=(second.reference_id,) if wide else ())
        store.clock.value += timedelta(hours=9)
    with store.database.read() as db:
        assert store.saved_data_owner(db) is None, "two owners stay two owners"
        identity = _identity(db, dict(principal_id=PRINCIPAL_ID, creator_account_id=ACCOUNT_ID), INSTALLATION_ID)
    assert identity.organization_id == first.organization_id
    assert count(store, "bridge_sessions") == 2


@pytest.mark.parametrize("state,ended", [
    ("open", "opened"), ("offered", "opened"), ("awaiting_confirmation", "opened"), ("confirmed", "opened"), ("confirmed", "confirmed")])
def test_a_session_stays_while_an_unfinished_pairing_depends_on_it(local, state, ended):
    """A later withdrawal finds the pairing through the session. Only a confirmed one also names who confirmed it."""
    store, pairing = local.store, local.service
    sessions = dict(opened=local.policy.identity.session_id, confirmed=operator_session(local).session_id)
    pairing.open(local.policy, local.account)
    if state != "open":
        claimed = pairing.claim("a" * 32)
        pairing.offer(claimed, local.request)
        window = pairing.persistence.window(claimed.pairing_id)
        if state != "offered":
            pairing.confirm_agent(claimed.pairing_id, _agent_confirmation(local, window))
        if state == "confirmed":
            pairing.persistence.confirm_window(
                claimed.pairing_id, expected_version=pairing.persistence.window(claimed.pairing_id).version,
                confirmation_principal_id="operator", confirmation_session_id=sessions["confirmed"], confirmed_at=local.clock.now)
    with store.database.transaction() as db:
        # Locking the desktop ends the session and leaves the window.
        db.execute("UPDATE bridge_sessions SET revoked_at=? WHERE session_id=?",
                   (local.clock.now.isoformat(timespec="microseconds"), sessions[ended]))
    operator_session(local)
    assert count(store, "bridge_sessions", f"session_id='{sessions[ended]}'") == 1
    assert count(store, "companion_pairing_windows", f"state='{state}'") == 1
    store.revoke(RevocationKey(RevocationScopeType.PRINCIPAL, "another person"), reason="withdrawn")
    assert count(store, "companion_pairing_windows", f"state='{state}'") == 0, "found through the session that ended"


@pytest.mark.parametrize("kind", ["installation_grant", "creator_account_binding"])
@pytest.mark.parametrize("kept_by", ["a declined pairing", "a pairing", "an account of an earlier store"])
def test_a_replaced_grant_stays_while_something_refers_to_it(local, kept_by, kind):
    store, first = local.store, local.grants[kind]
    if "pairing" in kept_by:
        _, offer = _awaiting(local)
        answer = local.service.confirm if kept_by == "a pairing" else local.service.cancel
        answer(local.policy, offer["pairing_id"], offer["version"])
    local.clock.now += timedelta(seconds=1)
    current = renew(store, kind, previous=first)
    if kept_by == "an account of an earlier store":
        with store.database.transaction() as db:
            db.execute("UPDATE authorized_account_binding_grants SET grant_reference_id=? WHERE grant_reference_id=?",
                       (first.reference_id, current.reference_id))
    store.revoke(RevocationKey(RevocationScopeType.BRIDGE_SESSION, local.policy.identity.session_id), reason="signed out")
    operator_session(local)
    assert count(store, "bridge_sessions") == 1, "the session that used the grant is gone"
    for _ in range(3):
        local.clock.now += timedelta(seconds=1)
        last, current = current, renew(store, kind, previous=current)
    names = {grant.reference_id for grant in store.verified_grants(include_revoked=True) if grant.grant_type == kind}
    assert {first.reference_id, last.reference_id, current.reference_id} < names and len(names) == 4


@pytest.mark.parametrize("clock_goes_back", [False, True])
def test_replaced_grants_end_and_stay_refused(store, clock_goes_back):
    kind, seen = "membership_snapshot", []
    for _ in range(6):
        seen.append(grants(store, kind)[-1])
        store.clock.value += timedelta(hours=10)
        renew(store, kind)
    current = grants(store, kind)[-1]
    assert len(grants(store, kind, revoked=True)) == 2, "the current one and the last one that it replaced"
    assert count(store, "auth_revocation_state", "scope_type='verified_grant' AND scope_id LIKE 'membership%'") == 2
    for old in seen:
        if clock_goes_back:
            store.clock.value = old.valid_from + timedelta(minutes=1)
        for present in (lambda: store.record_verified_grant(old),
                        lambda: store.replace_verified_grant(current.reference_id, old),
                        lambda: store.record_verified_grant(replace(old, reference_id="another-" + old.reference_id))):
            with pytest.raises((AuthenticationStateError, sqlite3.IntegrityError)):
                present()
    assert grants(store, kind) == [current]


def test_a_wider_role_cannot_come_back_with_an_older_grant(store):
    kind = "membership_snapshot"
    owner = grants(store, kind)[-1]
    assert owner.membership_roles == ("owner",)
    for _ in range(3):
        store.clock.value += timedelta(hours=10)
        reduced = renew(store, kind, membership_roles=("creator_operator",))
    with pytest.raises((AuthenticationStateError, sqlite3.IntegrityError)):
        store.replace_verified_grant(reduced.reference_id, owner)
    assert grants(store, kind)[-1].membership_roles == ("creator_operator",)


def test_the_newest_ended_grant_never_gets_older(store):
    """Also when the grant that the removed ones are measured against is withdrawn, which overwrites the reason that it ended."""
    kind, seen, newest = "membership_snapshot", [], INSTANT
    for step in ("renew", "renew", "renew", "withdraw the one replaced last", "renew", "withdraw the current one", "renew", "renew"):
        store.clock.value += timedelta(hours=10)
        current = grants(store, kind)[-1]
        if step == "renew":
            seen.append(current)
            renew(store, kind)
        elif step == "withdraw the current one":
            seen.append(current)
            withdraw(store, current)
            store.record_verified_grant(signed(store, current))
        else:
            withdraw(store, seen[-1])
        ended = set(grants(store, kind, revoked=True)) - set(grants(store, kind))
        assert max(grant.valid_from for grant in ended) == seen[-1].valid_from >= newest, step
        newest, current = seen[-1].valid_from, grants(store, kind)
        for old in seen:
            with pytest.raises((AuthenticationStateError, sqlite3.IntegrityError)):
                store.record_verified_grant(old)
        assert grants(store, kind) == current, step
    assert set(seen[:3]) & set(grants(store, kind, revoked=True)) == {seen[2]}, "a withdrawn grant is not a replaced one"


@pytest.mark.parametrize("newer_has_ended", [False, True])
def test_a_grant_that_arrives_late_is_refused_only_after_a_newer_one_ended(store, newer_has_ended):
    """Two browsers of one account share the grants of the installation, and the answers can overtake each other."""
    kind = "membership_snapshot"
    store.clock.value += timedelta(hours=1)
    late = signed(store, grants(store, kind)[-1])
    store.clock.value += timedelta(hours=1)
    newer = renew(store, kind)
    if not newer_has_ended:
        store.record_verified_grant(late)
        assert set(grants(store, kind)) == {late, newer}
        return
    withdraw(store, newer)
    with pytest.raises(AuthenticationStateError, match="older than an ended one"):
        store.record_verified_grant(late)
    assert grants(store, kind) == []
    store.clock.value += timedelta(seconds=1)
    repaired = signed(store, newer)
    store.record_verified_grant(repaired)
    assert grants(store, kind) == [repaired]


@pytest.mark.asyncio
@pytest.mark.parametrize("renewals", [1, 3])
async def test_the_first_setup_goes_on_after_its_stored_answer_is_refused(first_setup, monkeypatch, renewals):
    """The app closed before it noted that the first setup was complete, and renewals replaced its grants meanwhile."""
    clock = MutableClock(first_setup.clock[0])
    store = SQLiteAuthenticationStore(first_setup.path, clock=clock)
    store.clock, client, receipt = clock, _HandoffFixture(), first_setup.receipt
    client.key = SimpleNamespace(reopen_existing=lambda: first_setup.key)
    client.receipt = lambda request, *, before_send, key: dict(receipt)
    worker = _enrollment_worker(store, client)
    journey = worker.journeys.open()
    receipt["installation_id"] = first_setup.scope["installation_id"] = journey["installation_id"]
    receipt["operation_id"] = worker.journeys.new_operation()
    worker.journeys.update(journey["journey_id"], state="unknown", operation_id=receipt["operation_id"],
                           prepare_json=json.dumps({"profile": PROFILE}), scope_json=json.dumps(first_setup.scope))

    def answer():
        return tuple(signed(store, VerifiedGrantReference(
            reference_id="", grant_identifier="", grant_type=kind, grant_digest="", issuer=ISSUER, subject=SUBJECT,
            installation_id=receipt["installation_id"], creator_account_id=None, valid_from=clock.value, expires_at=clock.value,
            verified_at=clock.value, organization_id=receipt["organization_id"],
            installation_key_id=receipt["installation_key_id"], installation_key_jkt=receipt["installation_key_jkt"],
        )) for kind in ("installation_grant", "membership_snapshot"))

    stored = answer()
    answers = [stored, stored]
    store.record_verified_grants(stored)

    def recover(**request):
        store.record_verified_grants(answers.pop(0) if answers else answer())
        store.resolve_claim_submission(receipt["claim_id"], outcome=None, resolved_at=clock.value, enrolled_at=request["expected_enrolled_at"])

    async def goes_on(row):
        assert row["state"] == "completed"

    worker.grants.recover_bootstrap_v3 = recover
    monkeypatch.setattr(worker, "_continuity", goes_on)
    for _ in range(renewals):
        clock.value += timedelta(minutes=1)
        for grant in stored:
            renew(store, grant.grant_type)
    assert [store.verified_grant(grant.reference_id) is None for grant in stored] == [renewals > 1] * 2
    valid = store.verified_grants()
    for left in (1, 0):
        await worker._run(journey["journey_id"])
        assert len(answers) == left
        assert worker.journeys.get(journey["journey_id"])["state"] == "unknown"
        assert store.verified_grants() == valid
    clock.value += timedelta(seconds=30)
    await worker._run(journey["journey_id"])
    assert worker.journeys.get(journey["journey_id"])["state"] == "completed"
    assert not set(stored) & set(store.verified_grants())
    await worker.stop()


def test_an_account_that_waits_for_its_approval_keeps_the_replaced_one(store):
    """An interrupted approval is repeated with the stored answer, after renewals have replaced its grant."""
    kind, request = "creator_account_binding", "0198a1b2-c3d4-7300-8000-000000000070"
    approval = grants(store, kind)[-1]
    store.record_provisioning_candidate(ProvisioningCandidate(
        association_request_id=request, installation_id=approval.installation_id, onboarding_transaction_id="setup",
        organization_id=approval.organization_id, creator_account_id=ACCOUNT_ID, state=ProvisioningCandidateState.PENDING,
        requested_at=store.clock.value))
    for _ in range(3):
        store.clock.value += timedelta(hours=10)
        renew(store, kind)
    client = SimpleNamespace(acquire_creator_account_binding=lambda *_, **__: replace(approval, verified_at=store.clock.value))
    assert acquire_creator_account_binding(store=store, client=client, now=store.clock) == BindingAcquisitionStatus(request)
    assert store.provisioning_candidate(request).state is ProvisioningCandidateState.APPROVED
    assert approval not in grants(store, kind)
    store.clock.value += timedelta(hours=10)
    renew(store, kind)
    assert store.verified_grant(approval.reference_id) is None
    assert acquire_creator_account_binding(store=store, client=client, now=store.clock) == "binding_acquisition_unavailable"


@pytest.mark.parametrize("kind,other", [
    ("membership_snapshot", {}),
    ("license_entitlement", {}),
    ("creator_account_binding", dict(installation_id="another-installation")),
    ("creator_account_binding", dict(organization_id="another-organization")),
    ("creator_account_binding", dict(creator_account_id="another-account")),
], ids=["membership", "kind", "installation", "organization", "account"])
def test_a_pending_request_keeps_no_unrelated_grants(store, kind, other):
    approval = grants(store, "creator_account_binding")[-1]
    request = ProvisioningCandidate(
        association_request_id="0198a1b2-c3d4-7800-8000-000000000001", installation_id=approval.installation_id,
        onboarding_transaction_id="setup", organization_id=approval.organization_id, creator_account_id=ACCOUNT_ID,
        state=ProvisioningCandidateState.PENDING, requested_at=store.clock.value)
    store.record_provisioning_candidate(replace(request, **other))
    if kind == "license_entitlement":
        # A grant for the requested account need not be its approval.
        store.clock.value += timedelta(seconds=1)
        store.record_verified_grant(signed(store, approval, grant_type=kind))
    for _ in range(3):
        store.clock.value += timedelta(hours=10)
        renew(store, kind)
    assert len(grants(store, kind, revoked=True)) == 2


@pytest.mark.parametrize("earlier", [
    dict(installation_id="installation-2"),
    dict(installation_key_id="key-2"),
    dict(installation_key_jkt="thumbprint-2"),
    dict(installation_key_id=None, installation_key_jkt=None, organization_id=None, membership_id=None,
         allowed_creator_account_ids=None, membership_roles=None),
], ids=["installation", "key", "thumbprint", "before-key-fields"])
def test_an_earlier_installation_does_not_keep_later_memberships(store, earlier):
    kind = "membership_snapshot"
    current = grants(store, kind)[-1]
    old = replace(current, reference_id="given-up", grant_identifier="given-up", **earlier,
                  grant_digest=hashlib.sha256(b"given-up").hexdigest(), expires_at=INSTANT + timedelta(hours=1))
    store.record_verified_grant(old)
    for _ in range(4):
        store.clock.value += timedelta(hours=10)
        current = renew(store, kind, previous=current)
    assert len(grants(store, kind, revoked=True)) == 3 and old in grants(store, kind)


def test_ending_a_grant_uncovers_no_older_owner(store):
    """A replaced grant hides an older one that is still valid, also at a time that the clock is set back to."""
    kind, day = "membership_snapshot", timedelta(days=1)
    store.clock.value = INSTANT + day
    newer = replace(grants(store, kind)[-1], reference_id="other", grant_identifier="other", membership_id="membership-2",
                    grant_digest=hashlib.sha256(b"other").hexdigest(), valid_from=store.clock.value, verified_at=store.clock.value)
    store.record_verified_grant(newer)
    for _ in range(3):
        store.clock.value += day
        newer = renew(store, kind, previous=newer)
    owner = SavedDataOwner(CREDENTIAL_ID, PRINCIPAL_ID, ACCOUNT_ID, INSTALLATION_ID, INSTALLATION_KEY_ID, INSTALLATION_KEY_JKT,
                           newer.organization_id)
    answers = []
    for days in range(1, 5):
        store.clock.value = INSTANT + days * day + timedelta(hours=1)
        with store.database.read() as db:
            answers.append(store._saved_data_scope_current(db, owner, external_issuer=ISSUER, external_subject=SUBJECT))
    assert answers == [False, False, False, True]


def test_the_last_replaced_grant_of_another_line_is_retained(store):
    kind = "membership_snapshot"
    last = grants(store, kind)[-1]
    store.clock.value += timedelta(hours=1)
    renew(store, kind)
    for _ in range(2):
        store.clock.value += timedelta(hours=1)
        renew(store, "installation_grant")
    assert store.verified_grant(last.reference_id) is not None


def test_a_late_membership_after_the_clock_goes_back_can_name_the_same_owner(store):
    kind = "membership_snapshot"
    sign_in(store)
    owner = owner_answers(store)[0]
    assert owner is not None
    store.clock.value += timedelta(hours=1)
    other = signed(store, grants(store, kind)[-1], membership_id="another-membership")
    for day in (1, 2, 3):
        store.clock.value = INSTANT + timedelta(days=day)
        renew(store, kind)
    store.clock.value = INSTANT + timedelta(days=1, hours=1)
    store.record_verified_grant(replace(other, verified_at=store.clock.value))
    assert owner_answers(store)[0] == owner


def test_one_ticket_write_removes_at_most_32_expired_tickets(store):
    session = open_session(store)
    for _ in range(40):
        take_ticket(store, session)
    store.clock.value += timedelta(minutes=3)
    take_ticket(store, session)
    assert count(store, "runtime_tickets") == 9


def test_one_sign_in_removes_at_most_32_ended_sessions(store):
    for _ in range(40):
        open_session(store)
    store.clock.value += timedelta(hours=9)
    open_session(store)
    assert count(store, "bridge_sessions") == 9


def test_one_renewal_removes_at_most_32_replaced_grants(store, monkeypatch):
    kind = "membership_snapshot"
    with monkeypatch.context() as earlier:
        earlier.setattr(auth, "_remove_replaced_grants", lambda *_: None)
        for _ in range(40):
            store.clock.value += timedelta(hours=1)
            renew(store, kind)
    before = len(grants(store, kind, revoked=True))
    store.clock.value += timedelta(hours=1)
    renew(store, kind)
    assert len(grants(store, kind, revoked=True)) == before + 1 - 32


@pytest.mark.parametrize("write", ["session", "grant"])
def test_sessions_and_grants_clear_old_tickets_without_another_ticket(store, write):
    """Both writes clear a batch before counting the tickets that each deletion would read."""
    kind = "membership_snapshot"
    open_session(store)
    session = open_session(store)
    for _ in range(96):
        take_ticket(store, session)
    for left, sessions, recorded in [(64, 3, 3), (32, 2, 3), (0, 1, 3)]:
        store.clock.value += timedelta(hours=9)
        if write == "session":
            open_session(store)
            assert count(store, "bridge_sessions") == sessions
        else:
            renew(store, kind)
            assert len(grants(store, kind, revoked=True)) == recorded
        assert count(store, "runtime_tickets") == left
        assert count(store, "runtime_ticket_grants") == 3 * left
        assert bound_without_object(store) == 0


def test_an_earlier_store_is_cleared_step_by_step(store):
    sign_in(store)
    with store.database.transaction() as db:
        names = [column[1] for column in db.execute("PRAGMA table_info(auth_challenges)")]
        row = dict(zip(names, db.execute("SELECT * FROM auth_challenges").fetchone()))
        for number in range(100):
            db.execute(f"INSERT INTO auth_challenges({','.join(names)}) VALUES({','.join('?' * len(names))})",
                       tuple({**row, "challenge_id": f"old-{number}", "secret_digest": f"{number:064}"}.values()))
            db.execute("INSERT INTO auth_revocation_bindings SELECT object_type,?,scope_type,scope_id,observed_version "
                       "FROM auth_revocation_bindings WHERE object_id=?", (f"old-{number}", row["challenge_id"]))
    store.clock.value += timedelta(hours=1)
    left = [101]
    while left[-1] > 1 and len(left) < 12:
        sign_in(store)
        store.clock.value += timedelta(minutes=10)
        left.append(count(store, "auth_challenges"))
    assert left[1] > 1, "one sign-in removes a limited number"
    assert left[-1] == 1
    assert bound_without_object(store) == 0


def test_the_sign_in_routes_refuse_a_removed_challenge(store):
    """The clock goes back after the removal, so only the missing row can refuse the first answer."""
    service = WebAuthnService(store, relying_party_id=RP_ID, expected_origin=ORIGIN, relying_party_name="Local analytics",
                              challenge_ttl_seconds=300, session_ttl_seconds=3_600, clock=store.clock)
    application = _application(policy=lambda: _policy(store), authority_port=WebAuthnAuthorityPort(store, clock=store.clock), service=service)
    headers = {"X-CSRF-Token": api_security.csrf_token(_policy(store))}
    with TestClient(application, base_url=ORIGIN) as client:
        def begin():
            return _authentication_payload(store.key, client.post("/api/v1/webauthn/login/begin", headers=headers).json()["challenge"])

        def finish(answer):
            return client.post("/api/v1/webauthn/login/finish", json=answer, headers=headers).status_code

        unanswered = begin()
        store.clock.value += timedelta(minutes=6)
        answer = begin()
        assert count(store, "auth_challenges") == 1
        store.clock.value = INSTANT + timedelta(minutes=1)
        assert finish(unanswered) == 400
        assert count(store, "bridge_sessions") == 0
        assert [finish(answer), finish(answer)] == [200, 400]


def test_the_routes_refuse_the_cookie_of_a_removed_session(monkeypatch, tmp_path):
    store = _seeded_store(tmp_path / "auth.sqlite3", datetime.now(timezone.utc))
    key = ec.generate_private_key(ec.SECP256R1())
    _register_public_key(store, key)
    monkeypatch.setattr(settings, "websocket_auth_mode", "local_session")
    monkeypatch.setattr(settings, "auth_database_path", store.database.path)
    monkeypatch.setattr(api_security, "build_runtime_policy", store.build_runtime_policy)
    application, name = _application(), settings.bridge_session_cookie_name
    application.get("/test/session")(lambda policy=Depends(api_security.get_authenticated_runtime_policy): policy.identity.session_id)
    with TestClient(application, base_url=ORIGIN) as client:
        def sign_in_over_http(counter):
            client.cookies.clear()
            begun = client.post("/api/v1/webauthn/login/begin", headers={"Origin": ORIGIN}).json()
            answer = _authentication_payload(key, begun["challenge"], counter=counter)
            return client.post("/api/v1/webauthn/login/finish", json=answer, headers={"Origin": ORIGIN}).cookies[name]

        def reads(cookie):
            client.cookies.clear()
            return client.get("/test/session", headers={"Cookie": f"{name}={cookie}"}).status_code

        ended = sign_in_over_http(1)
        assert reads(ended) == 200
        with store.database.read() as db:
            session = db.execute("SELECT session_id FROM bridge_sessions").fetchone()[0]
        store.revoke(RevocationKey(RevocationScopeType.BRIDGE_SESSION, session), reason="signed out")
        assert reads(ended) == 401
        current = sign_in_over_http(2)
        assert count(store, "bridge_sessions") == 1
        assert [reads(ended), reads(current)] == [401, 200]


PURPOSES = dict(installation_grant="installation-binding", creator_account_binding="installation-binding",
                membership_snapshot="membership", license_entitlement="license")


def signed_text(bundle, kind):
    return bundle.creator_bindings[_ACCOUNT_ID] if kind == "creator_account_binding" else bundle.tokens[kind]


def with_text(bundle, kind, token):
    if kind == "creator_account_binding":
        return replace(bundle, creator_bindings={**bundle.creator_bindings, _ACCOUNT_ID: token})
    return replace(bundle, tokens={**bundle.tokens, kind: token})


def sign(bundle, kind, seconds, number, **claims):
    """What the service signs so many seconds after the first grant of this kind."""
    first = signed_text(bundle, kind)
    payload = _payload(first)
    payload |= {name: payload[name] + seconds for name in ("iat", "nbf", "exp")} | {"jti": f"0198a1b2-c3d4-7100-8000-{number:012}"} | claims
    header = _payload("." + first)
    return _token(payload, header["typ"], header, bundle.purpose_keys[PURPOSES[kind]])


def ask_for_the_account(client, association):
    client._store.record_provisioning_candidate(ProvisioningCandidate(
        association.association_request_id, association.installation_id, association.onboarding_transaction_id,
        association.organization_id, association.creator_account_id, ProvisioningCandidateState.PENDING, client._now()))


def approve_account(client):
    """The app asks for the account once more and records the approval that the service returns."""
    store = client._store
    request = f"0198a1b2-c3d4-7800-8000-{count(store, 'provisioning_candidates') + 1:012}"
    association = _association(request_id=request)
    client._transport.association_accounts[request] = association.creator_account_id
    ask_for_the_account(client, association)
    try:
        assert acquire_creator_account_binding(store=store, client=client, now=client._clock) == BindingAcquisitionStatus(request)
    except AuthenticationStateError:
        store.cancel_provisioning_candidate(request, resolved_at=client._now())
        raise


def complete_saved_request(client):
    """The app records the approval that the service returns for the account request it has saved."""
    store, now, claim = client._store, client._now(), client._transport.claim
    association, contexts = _association(request_id="0198a1b2-c3d4-7800-8000-000000000001"), InstallationContinuationStore(store)
    key = client._installation_key.reopen_existing = client._installation_key.ensure_ready
    first_time = store.provisioning_candidate(association.association_request_id) is None
    if first_time:
        store.record_claim_submission(ClaimSubmission(
            claim.claim_id, claim.onboarding_transaction_id, claim.organization_id, claim.installation_id, now))
        store.resolve_claim_submission(claim.claim_id, outcome=None, resolved_at=now)
        ask_for_the_account(client, association)
    with store.database.transaction() as db:
        request = contexts.admit_desktop_context(db, journey_id=None, reopen_key=key)
    if first_time:
        contexts.begin_prepare(request)
        contexts.bind_result(request, continuation_id=CONTEXT, expires_at=(now + timedelta(minutes=20)).isoformat(), epoch=EPOCH,
                             revision=1, provider_state="approved")
    member = next(grant.reference_id for grant in store.verified_grants() if grant.grant_type == "membership_snapshot")
    approval = client.accept_continuation_binding(signed_text(client._transport.bundle, "creator_account_binding"), association,
                                                  membership_reference_id=member)
    contexts.complete_binding(request, approval, membership_reference_id=member)


def hosted_renewals(tmp_path, bundle, claim, device, kind="installation_grant", approve=approve_account):
    """One grant of one installation, renewed through the app's own client and refresh lifecycle."""
    client, store, transport, _ = _client(tmp_path, bundle, claim)
    key = bundle.installation_key
    store.reserve_installation_key(InstallationKeyReservation(key.provider_name, key.provider_key_name, key.algorithm, key.created_at))
    store.activate_installation_key(key)
    clock = RefreshClock()
    _refresh_clock(client, store, clock)
    client.consume_claim(claim, device)
    if kind == "creator_account_binding":
        approve(client)
    start = clock.now
    lifecycle = GrantRefreshLifecycle(lambda: store, lambda _: client, clock=lambda: clock.now, monotonic=lambda: clock.elapsed)

    def current():
        return next(grant for grant in store.verified_grants() if grant.grant_type == kind)

    original = current()

    def renew_with(seconds, number):
        """The service answers the renewal of the current grant with one that it signed so many seconds after the first."""
        clock.now = max(clock.now, start + timedelta(seconds=seconds))
        presented = with_text(bundle, kind, sign(bundle, kind, 0, 0, jti=current().grant_identifier))
        _respond_with_replacement(transport, presented, kind, issued_at=int(original.valid_from.timestamp()) + seconds,
                                  changes={"jti": f"0198a1b2-c3d4-7100-8000-{number:012}"})
        return lifecycle.refresh(current().reference_id).state

    return client, original, current, renew_with


def test_an_older_grant_is_refused_and_the_next_renewal_repairs_it(tmp_path, bundle, claim, device):
    client, original, current, renew_with = hosted_renewals(tmp_path, bundle, claim, device)
    assert [renew_with(10, 110), renew_with(20, 120)] == ["updated", "updated"]
    assert client._store.verified_grant(original.reference_id) is None
    third, before = current(), everything(client._store)
    for seconds, number in ((0, int(original.grant_identifier[-12:])), (5, 105), (10, 110)):
        assert renew_with(seconds, number) == "unknown"
    assert (current(), everything(client._store)) == (third, before), "a refused renewal leaves nothing behind"
    assert renew_with(30, 130) == "updated"
    assert current().valid_from == original.valid_from + timedelta(seconds=30)


def test_grants_signed_in_one_second_replace_each_other_and_go_together(tmp_path, bundle, claim, device):
    client, _, current, renew_with = hosted_renewals(tmp_path, bundle, claim, device)
    same_second = (110, 111, 112)
    assert [renew_with(10, number) for number in same_second] == ["updated"] * 3
    last = current()
    assert [renew_with(10, number) for number in same_second[:2]] == ["unknown"] * 2, "both are still recorded"
    assert current() == last
    for second in (20, 30):
        assert renew_with(second, 100 + second) == "updated"
        last = current()
        assert [renew_with(10, number) for number in same_second] == ["unknown"] * 3
        assert current() == last
    assert len([grant for grant in client._store.verified_grants(include_revoked=True) if grant.grant_type == last.grant_type]) == 2


@pytest.mark.parametrize("current_is", ["withdrawn", "still valid"])
@pytest.mark.parametrize("kind,approve", [
    ("installation_grant", None), ("license_entitlement", None),
    ("creator_account_binding", approve_account), ("creator_account_binding", complete_saved_request),
], ids=["installation", "licence", "account", "account of a saved request"])
def test_a_removed_grant_stays_refused_for_the_next_member(tmp_path, bundle, claim, device, kind, approve, current_is):
    """Only a membership names its person. The service's answer carries the other grants unchanged when it is for somebody else."""
    client, original, current, renew_with = hosted_renewals(tmp_path, bundle, claim, device, kind, approve)
    store, person = client._store, dict(issuer=original.issuer, subject="the next member")
    assert [renew_with(10, 110), renew_with(20, 120)] == ["updated", "updated"]
    assert store.verified_grant(original.reference_id) is None
    if current_is == "withdrawn":
        withdraw(store, current())
    withdraw(store, next(grant for grant in store.verified_grants() if grant.grant_type == "membership_snapshot"))

    def joins(number, **texts):
        """The next member takes over the installation, with grants that the service signs now and the given ones."""
        answer = {name: sign(bundle, name, 20, number + place) for place, name in enumerate(bundle.tokens)}
        answer["membership_snapshot"] = sign(
            bundle, "membership_snapshot", 20, number + 9, ciam_issuer=person["issuer"], ciam_subject=person["subject"],
            sub="principal:" + _b64url(_canonical(person)), membership_id="0198a1b2-c3d4-7200-8000-000000000009")
        client._transport = StoredClaimTransport(replace(bundle, tokens=answer | texts), claim)
        client.consume_claim(claim, device)

    def presents(number, text):
        if approve is None:
            return joins(number, **{kind: text})
        client._transport.bundle = with_text(bundle, kind, text)
        approve(client)

    if approve is not None:
        joins(200)
    before = everything(store)["verified_grant_references"]
    # A saved request records no approval at all beside another person's valid one.
    beside_a_valid_one = approve is complete_saved_request and current_is == "still valid"
    with pytest.raises(AuthenticationStateError, match="binding changed" if beside_a_valid_one else "older than an ended one"):
        presents(300, signed_text(bundle, kind))
    assert everything(store)["verified_grant_references"] == before
    if beside_a_valid_one:
        withdraw(store, current())
    presents(400, sign(bundle, kind, 20, 499))
    assert [grant.valid_from for grant in grants(store, kind, subject=person["subject"])] == [original.valid_from + timedelta(seconds=20)]


@pytest.mark.parametrize("asked", [name for name in inspect.signature(HostedGrantClient._verified_reference).parameters if name not in (
    "self", "token", "payload", "grant_type", "requested_account_ids")])
@pytest.mark.parametrize("kind", PURPOSES)
def test_a_grant_line_compares_nothing_that_the_signed_text_leaves_open(tmp_path, bundle, claim, kind, asked):
    """One signed text, verified with one of the caller's values changed. It is refused, or what differs isn't compared."""
    client, text = _client(tmp_path, bundle, claim)[0], signed_text(bundle, kind)
    values = dict(organization_id=claim.organization_id, installation_id=claim.installation_id, key=bundle.installation_key,
                  external_issuer=_payload(bundle.tokens["membership_snapshot"])["ciam_issuer"],
                  external_subject=_payload(bundle.tokens["membership_snapshot"])["ciam_subject"])

    def verified(**other):
        return client._verified_reference(text, _payload(text), grant_type=kind, requested_account_ids=(), **values | other)

    first = verified()
    try:
        second = verified(**{asked: _installation_key_reference() if asked == "key" else "another"})
    except GrantVerificationRefused:
        assert kind == "membership_snapshot" or not asked.startswith("external")
        return
    differs = {field.name for field in fields(first) if getattr(first, field.name) != getattr(second, field.name)}
    assert differs and not differs & set(re.findall(r"g\.(\w+) IS ", _OLDER_IN_LINE))


@pytest.mark.parametrize("field", [field.name for field in fields(VerifiedGrantReference) if field.name not in (
    "reference_id", "grant_identifier", "grant_digest", "valid_from", "expires_at", "verified_at", "compact_jws",
    "allowed_creator_account_ids", "membership_roles", "issuer", "subject")])
def test_an_ended_grant_refuses_no_grant_of_another_line(store, field):
    kind = "creator_account_binding"
    store.clock.value += timedelta(seconds=1)
    other = signed(store, grants(store, kind)[-1],
                   **{field: {"grant_type": "membership_snapshot", "approval_revision": 2}.get(field, "other")})
    for _ in range(2):
        store.clock.value += timedelta(hours=1)
        renew(store, kind)
    store.record_verified_grant(other)
    assert store.verified_grant(other.reference_id) == other


@pytest.mark.parametrize("person", [dict(issuer="https://identity.test.invalid/another"), dict(subject="the next member")], ids=["issuer", "subject"])
def test_a_renewal_keeps_its_person(store, person):
    previous = grants(store, "installation_grant")[-1]
    store.clock.value += timedelta(seconds=1)
    with pytest.raises(AuthenticationStateError, match="context is stale"):
        store.replace_verified_grant(previous.reference_id, signed(store, previous, **person), expected=previous)
    store.replace_verified_grant(previous.reference_id, signed(store, previous), expected=previous)


def test_a_late_denial_of_a_removed_grant_changes_nothing(tmp_path, bundle, claim, device):
    """The service refuses the first grant while two renewals have already replaced it."""
    client, original, current, renew_with = hosted_renewals(tmp_path, bundle, claim, device)
    store, transport, denial = client._store, client._transport, _signed_denial(bundle, "installation_grant")
    request, transport.refresh_mode, seen = transport.request, "success", []

    def answer_late(method, path, *, json_body):
        transport.request = request
        answer = request(method, path, json_body=json_body) if path.endswith("/proof-challenges") else None
        if answer is None:
            seen.extend([renew_with(10, 110), renew_with(20, 120), store.verified_grant(original.reference_id), everything(store)])
            return _json_response(403, {"denial_jws": denial})
        transport.request = answer_late
        return answer

    transport.request = answer_late
    assert client.refresh_reference(original.reference_id).state == "unknown"
    assert seen[:3] == ["updated", "updated", None]
    assert everything(store) == seen[3]
    assert current().valid_from == original.valid_from + timedelta(seconds=20)


def test_a_revocation_of_a_removed_record_keeps_it_refused(store):
    """No part of the app revokes one that is gone. Whoever does leaves the revocation and nothing else."""
    gone_grant, gone_session = grants(store, "membership_snapshot")[-1], open_session(store)
    for _ in range(3):
        store.clock.value += timedelta(hours=9)
        open_session(store)
        renew(store, "membership_snapshot")
    assert store.verified_grant(gone_grant.reference_id) is None
    for scope, name in ((RevocationScopeType.VERIFIED_GRANT, gone_grant.reference_id),
                        (RevocationScopeType.BRIDGE_SESSION, gone_session.session_id)):
        before = everything(store)
        assert store.revoke(RevocationKey(scope, name), reason="withdrawn") == 1
        after = everything(store)
        assert [table for table in before if before[table] != after[table]] == ["auth_revocation_state", "authorization_epoch"]
        assert len(after["auth_revocation_state"] - before["auth_revocation_state"]) == 1
    store.clock.value = INSTANT
    assert store.read_bridge_session(gone_session.session_value) is None
    with pytest.raises(AuthenticationStateError):
        store.record_verified_grant(gone_grant)


@pytest.mark.parametrize("at_once", [True, False])
def test_two_browsers_keep_each_others_session_ticket_and_pairing_window(local, at_once):
    store = local.store

    def browse(rounds=5):
        return [(session, *take_ticket(store, session)) for session in (operator_session(local) for _ in range(rounds))]

    ended = browse()
    local.clock.now += timedelta(minutes=15)
    local.policy = operator_session(local).policy
    pairing, awaiting = _awaiting(local)
    if at_once:
        with ThreadPoolExecutor(2) as browsers:
            opened = [entry for work in [browsers.submit(browse) for _ in range(2)] for entry in work.result(TEST_WAIT_SECONDS)]
    else:
        opened = browse() + browse()
    assert count(store, "runtime_tickets") == len(opened)
    assert count(store, "bridge_sessions") == 1 + len(opened)
    assert not any(store.read_bridge_session(session.session_value) for session, _, _ in ended)
    for session, ticket, binding in opened:
        assert store.read_bridge_session(session.session_value)
        assert [bool(store.consume_ticket(ticket, binding)) for _ in range(2)] == [True, False]
    local.service.confirm(local.policy, awaiting["pairing_id"], awaiting["version"])
    assert local.service.outcome(pairing) == "confirmed"


def test_a_session_that_ended_before_its_ticket_goes_after_it(store):
    ended = sign_in(store)
    ticket, binding = take_ticket(store, ended)
    store.revoke(RevocationKey(RevocationScopeType.BRIDGE_SESSION, ended.session_id), reason="signed out")
    row = f"session_id='{ended.session_id}'"
    take_ticket(store, sign_in(store))
    assert count(store, "bridge_sessions", row) == 1
    store.clock.value += timedelta(minutes=3)
    take_ticket(store, sign_in(store))
    sign_in(store)
    assert count(store, "bridge_sessions", row) == count(store, "auth_revocation_state", f"scope_id='{ended.session_id}'") == 0
    store.clock.value = INSTANT
    assert store.consume_ticket(ticket, binding) is None and store.read_bridge_session(ended.session_value) is None


def test_a_clock_that_runs_ahead_during_a_sign_in_admits_nothing_that_it_ended(store):
    """A second browser signs in while the clock is a year ahead. What it removed stays refused when the clock is right again."""
    first = sign_in(store)
    ticket, binding = take_ticket(store, first)
    begun = store.issue_webauthn_challenge(CHALLENGE, expires_at=INSTANT + timedelta(minutes=5))
    store.clock.value = INSTANT + timedelta(days=365)
    take_ticket(store, sign_in(store))
    sign_in(store)
    store.clock.value = INSTANT + timedelta(minutes=1)
    assert store.consume_webauthn_challenge(begun.value, CHALLENGE) is None
    assert store.consume_ticket(ticket, binding) is None
    assert store.read_bridge_session(first.session_value) is None
    assert store.read_bridge_session(sign_in(store).session_value)


def test_a_removal_that_breaks_off_changes_nothing(store):
    """Each kind breaks off at the second row that it removes, so the first one has to come back."""
    for _ in range(4):
        store.clock.value += timedelta(seconds=20)
        renew(store, "membership_snapshot")
        take_ticket(store, sign_in(store))
    current = open_session(store)
    store.clock.value += timedelta(minutes=6)
    for table, act in (
        ("auth_challenges", lambda: store.issue_webauthn_challenge(CHALLENGE, expires_at=store.clock.value + timedelta(minutes=5))),
        ("runtime_tickets", lambda: take_ticket(store, current)),
        ("bridge_sessions", lambda: open_session(store)),
        ("verified_grant_references", lambda: renew(store, "membership_snapshot")),
    ):
        before = everything(store)
        rows = len(before[table])
        with store.database.transaction() as db:
            db.execute(f"CREATE TRIGGER broken BEFORE DELETE ON {table} WHEN (SELECT count(*) FROM {table})<={rows} "
                       "BEGIN SELECT RAISE(ABORT, 'broken off'); END")
        with pytest.raises(sqlite3.DatabaseError, match="broken off"):
            act()
        assert everything(store) == before, table
        with store.database.transaction() as db:
            db.execute("DROP TRIGGER broken")
        act()
        assert count(store, table) < rows, table


def test_a_backup_from_before_the_removal_is_refused(tmp_path):
    (tmp_path / "live").mkdir()
    clock = prepared(tmp_path / "live" / "auth.sqlite3").clock
    owner = make_pair(tmp_path / "live", installation_id=INSTALLATION_ID)
    store = owner.authentication
    store._clock = store.clock = clock
    ended = [sign_in(store) for _ in range(3)]
    create_authoritative_backup(owner, tmp_path / "set")
    clock.value += timedelta(hours=9)
    sign_in(store)
    assert count(store, "bridge_sessions") == 1
    with pytest.raises(SQLiteBackupError, match="security_incompatible"):
        restore_authoritative_backup(offline(owner), tmp_path / "set")
    clock.value = INSTANT
    assert not any(store.read_bridge_session(session.session_value) for session in ended)
