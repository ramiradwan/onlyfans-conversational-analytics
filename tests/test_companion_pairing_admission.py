from __future__ import annotations

import base64
import asyncio
import hashlib
import secrets
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields, replace
from datetime import datetime, timedelta, timezone

import pytest

from app.core.trusted_extensions import STORE_EXTENSIONS
from app.persistence import sqlite_api as sqlite3
from app.persistence.auth import (
    AgentChallengeBinding,
    AuthenticationStateError,
    AuthorizedAccountBinding,
    BridgeSessionIssue,
    ClaimSubmission,
    InstallationKeyReference,
    InstallationKeyReservation,
    ProvisioningCandidate,
    ProvisioningCandidateState,
    RevocationKey,
    RevocationScopeType,
    SQLiteAuthenticationStore,
    TicketPurpose,
    VerifiedGrantReference,
    WebAuthnCredential,
)
from app.persistence.companion_pairing import (
    CompanionPairingCASMismatch,
    CompanionPairingConflict,
    CompanionPairingGrantUnavailable,
    CompanionPairingPersistence,
    CompanionPairingState,
    CompanionPairingStateError,
    CompanionPin,
)
from app.provisioning.progress_reporting import OnboardingProgressCoordinator

pytestmark = [pytest.mark.ci_tier('fast')]
CHROME, EDGE = STORE_EXTENSIONS


@dataclass
class Clock:
    at: datetime

    def __call__(self):
        return self.at


@pytest.fixture
def context(tmp_path):
    clock = Clock(datetime(2026, 9, 12, tzinfo=timezone.utc))
    store = SQLiteAuthenticationStore(tmp_path / "auth.sqlite3", clock=clock)
    store.reserve_installation_key(
        InstallationKeyReservation("test", "test", "ES256", clock.at)
    )
    store.activate_installation_key(
        InstallationKeyReference(
            "test",
            "test",
            "ES256",
            "key-1",
            "thumbprint-1",
            "{}",
            clock.at,
            clock.at,
        )
    )
    grants = tuple(
        _grant(clock, kind)
        for kind in (
            "installation_grant",
            "creator_account_binding",
            "membership_snapshot",
        )
    )
    store.record_verified_grants(grants)
    store.register_webauthn_credential(
        WebAuthnCredential(
            "credential",
            "operator",
            "issuer",
            "subject",
            "brain",
            b"public",
            0,
            clock.at,
        )
    )
    session = store.issue_bridge_session(
        BridgeSessionIssue(
            "credential",
            "operator",
            "creator",
            "operator",
            clock.at + timedelta(hours=1),
            tuple(grant.reference_id for grant in grants),
        )
    )
    pairing = CompanionPairingPersistence(store)
    return store, pairing, clock, session


def _grant(clock, kind, suffix="", retained=True):
    reference = kind + suffix
    token = "header.payload." + reference
    return VerifiedGrantReference(
        reference_id=reference,
        grant_identifier="id-" + reference,
        grant_type=kind,
        grant_digest=hashlib.sha256(token.encode("ascii")).hexdigest(),
        issuer="issuer",
        subject="subject",
        installation_id="brain",
        creator_account_id="creator" if kind == "creator_account_binding" else None,
        valid_from=clock.at - timedelta(minutes=1),
        expires_at=clock.at + timedelta(hours=2),
        verified_at=clock.at,
        organization_id="organization",
        installation_key_id="key-1",
        installation_key_jkt="thumbprint-1",
        compact_jws=token if retained else None,
    )


def _approve(context):
    store, _, clock, _ = context
    store.record_provisioning_candidate(
        ProvisioningCandidate(
            "association",
            "brain",
            "onboarding",
            "organization",
            "creator",
            ProvisioningCandidateState.PENDING,
            clock.at,
        )
    )
    assert store.approve_provisioning_candidate("association", resolved_at=clock.at)
    store.record_authorized_account_binding(
        AuthorizedAccountBinding(
            "creator",
            "brain",
            "platform-creator",
            "association",
            "a" * 64,
            clock.at,
            ("installation_grant", "creator_account_binding"),
        )
    )


def _open(context, label="first", session_id=None):
    _, pairing, clock, session = context
    return pairing.open_authorized_window(
        session_id=session_id or session.session_id,
        creator_account_id="creator",
        pairing_id=hashlib.sha256(label.encode()).digest(),
        opened_at=clock.at,
        expires_at=clock.at + timedelta(minutes=5),
        brain_nonce=b"n" * 32,
        brain_noise_public_key=b"b" * 32,
        wrapped_brain_noise_private_key=b"protected-test-noise-private-key",
    )


def _await(context, label="first", extension_id=CHROME):
    _, pairing, clock, _ = context
    _open(context, label)
    window = pairing.claim_request(extension_id)
    window = pairing.offer_window(
        window.pairing_id,
        expected_version=window.version,
        agent_installation_id="agent",
        agent_identity_jwk='{"kty":"EC"}',
        agent_identity_thumbprint="agent-thumbprint",
        agent_noise_public_key=b"a" * 32,
        agent_nonce=b"q" * 32,
        pairing_digest=b"p" * 32,
        grant_digest=b"g" * 32,
        installation_grant_reference_id=window.installation_grant_reference_id,
        creator_account_binding_reference_id=window.creator_account_binding_reference_id,
        offered_at=clock.at,
    )
    return pairing.await_confirmation(
        window.pairing_id, expected_version=window.version, at=clock.at
    )


def _confirm(context, window):
    _, pairing, clock, session = context
    return pairing.confirm_and_admit(
        window.pairing_id,
        expected_version=window.version,
        confirmation_principal_id="operator",
        confirmation_session_id=session.session_id,
        confirmed_at=clock.at,
    )


def _consume_claim(context):
    store, _, clock, _ = context
    store.record_claim_submission(
        ClaimSubmission("claim", "onboarding", "organization", "brain", clock.at)
    )
    assert store.resolve_claim_submission(
        "claim", outcome=None, resolved_at=clock.at
    )


@pytest.mark.parametrize("loss", ["expired", "revoked"])
def test_pairing_readiness_uses_current_retained_authority(context, loss):
    store, pairing, clock, _ = context
    assert pairing.current_pairing_state("creator") == "missing"
    _approve(context)
    pin = _confirm(context, _await(context))
    assert pairing.current_pairing_state("creator") == "verified"
    assert pairing.current_pairing_state("another-creator") == "missing"
    if loss == "expired":
        clock.at += timedelta(hours=2)
    else:
        store.revoke(RevocationKey(RevocationScopeType.AGENT_PAIRING, base64.urlsafe_b64encode(
            pin.pairing_id).rstrip(b"=").decode("ascii")))
    assert pairing.current_pairing_state("creator") != "verified"


def test_consuming_claim_derives_prior_confirmation_before_reconciliation(context):
    store, _, _, _ = context
    _approve(context)
    _confirm(context, _await(context))
    assert not store.onboarding_progress_events()
    _consume_claim(context)
    assert [row.milestone for row in store.onboarding_progress_events()] == [
        "installed", "enrolled", "account-bound",
    ]


def test_alternate_writer_and_nested_rollback_finalize_only_committed_evidence(context):
    store, _, clock, _ = context
    _approve(context)
    _consume_claim(context)
    _confirm(context, _await(context))
    with store.database.transaction() as db:
        db.execute("DELETE FROM onboarding_progress_outbox WHERE milestone='account-bound'")
        db.execute("UPDATE agent_pairings SET confirmed_at=NULL")
    with store.database.transaction() as db:
        db.execute("SAVEPOINT inner_write")
        db.execute("UPDATE agent_pairings SET confirmed_at=created_at")
        db.execute("ROLLBACK TO inner_write")
        db.execute("RELEASE inner_write")
    assert len(store.onboarding_progress_events()) == 2
    with store.database.transaction() as db:
        db.execute("UPDATE agent_pairings SET confirmed_at=created_at")
    assert [row.milestone for row in store.onboarding_progress_events()][-1] == "account-bound"
    with pytest.raises(sqlite3.IntegrityError, match="verified configuration"):
        with store.database.transaction() as db:
            db.execute("UPDATE agent_pairings SET first_configuration_at=created_at")
    assert len(store.onboarding_progress_events()) == 3
    with store.database.connect() as db:
        db.execute("BEGIN")
        db.execute("DELETE FROM onboarding_progress_outbox WHERE milestone='account-bound'")
        db.execute("UPDATE agent_pairings SET confirmed_at=?", (clock.at.isoformat(),))
    db.close()
    assert len(store.onboarding_progress_events()) == 2
    reopened = SQLiteAuthenticationStore(store.database.path, clock=clock)
    assert [row.milestone for row in reopened.onboarding_progress_events()][-1] == "account-bound"


def test_reopen_derives_eligible_prior_pin_with_no_pending_marker(context):
    store, _, clock, _ = context
    _approve(context)
    _consume_claim(context)
    _confirm(context, _await(context))
    with store.database.transaction() as db:
        db.execute("DELETE FROM onboarding_progress_outbox WHERE milestone='account-bound'")
    assert len(store.onboarding_progress_events()) == 2
    reopened = SQLiteAuthenticationStore(store.database.path, clock=clock)
    assert [row.milestone for row in reopened.onboarding_progress_events()][-1] == "account-bound"


def test_failed_finalization_rolls_back_configuration_and_fact(context, monkeypatch):
    store, pairing, _, _ = context
    _approve(context)
    _consume_claim(context)
    pin = _confirm(context, _await(context))
    session = pairing.session_authority(pin.pairing_id).binding("authenticated-session")
    with store.database.transaction() as db:
        db.execute("UPDATE agent_pairings SET companion_confirmation_method='browser_verified'")
    original = store._enqueue_companion_progress_in_transaction

    def fail(db, milestone, **kwargs):
        original(db, milestone, **kwargs)
        if milestone == "first-capture-ready":
            assert db.execute("SELECT first_configuration_at FROM agent_pairings").fetchone()[0]
            assert db.execute("SELECT count(*) FROM onboarding_progress_outbox").fetchone()[0] == 4
            raise RuntimeError("injected evidence write failure")

    monkeypatch.setattr(store, "_enqueue_companion_progress_in_transaction", fail)
    with pytest.raises(RuntimeError, match="injected evidence"):
        store.record_companion_configuration(session, current=lambda: True)
    assert pairing.companion_pin(pin.pairing_id).first_configuration_at is None
    assert len(store.onboarding_progress_events()) == 3


def test_companion_confirmation_queues_exactly_one_account_fact(context):
    _approve(context)
    _consume_claim(context)
    store, pairing, clock, _ = context
    awaiting = _await(context)
    assert store.onboarding_progress_events()[-1].milestone == "enrolled"
    pin = _confirm(context, awaiting)
    events = [e for e in store.onboarding_progress_events() if e.milestone == "account-bound"]
    assert len(events) == 1
    assert events[0].occurred_at == clock.at
    assert pairing.companion_pin(pin.pairing_id) is not None
    with pytest.raises(CompanionPairingCASMismatch):
        _confirm(context, awaiting)
    _confirm(context, _await(context, "replacement"))
    assert [e for e in store.onboarding_progress_events() if e.milestone == "account-bound"] == events


def test_failed_companion_confirmation_queues_no_account_fact(context, monkeypatch):
    _approve(context)
    _consume_claim(context)
    store, pairing, _, _ = context
    awaiting = _await(context)

    def fail(_connection):
        raise RuntimeError("injected admission failure")

    monkeypatch.setattr(store, "_increment_authorization_epoch", fail)
    with pytest.raises(RuntimeError, match="injected"):
        _confirm(context, awaiting)
    assert pairing.companion_pin(awaiting.pairing_id) is None
    assert all(e.milestone != "account-bound" for e in store.onboarding_progress_events())
    monkeypatch.undo()
    _confirm(context, awaiting)
    assert [e.milestone for e in store.onboarding_progress_events()].count("account-bound") == 1


def test_existing_companion_pin_reconciles_missing_facts_once(context):
    _approve(context)
    _consume_claim(context)
    store, pairing, clock, _ = context
    pin = _confirm(context, _await(context))
    session = pairing.session_authority(pin.pairing_id).binding("authenticated-session")
    with store.database.transaction() as connection:
        connection.execute("DELETE FROM onboarding_progress_outbox WHERE milestone = 'account-bound'")
    assert not any(e.milestone == "account-bound" for e in store.onboarding_progress_events())
    getattr(store, "reconcile_onboarding_progress", lambda **kwargs: None)(observed_at=clock.at)
    assert [e.milestone for e in store.onboarding_progress_events()].count("account-bound") == 1
    assert not any(e.milestone == "first-capture-ready" for e in store.onboarding_progress_events())
    store.record_companion_configuration(session, current=lambda: True)
    events = store.onboarding_progress_events()
    assert [e.milestone for e in events].count("first-capture-ready") == 1
    store.record_companion_configuration(session, current=lambda: True)
    assert store.onboarding_progress_events() == events


def test_repeated_configuration_changes_the_store_only_when_it_adds_a_fact(context):
    store, pairing, _, _ = context
    _approve(context)
    pin = _confirm(context, _await(context))
    session = pairing.session_authority(pin.pairing_id).binding("authenticated-session")
    store.record_companion_configuration(session, current=lambda: True)
    commits = []
    with store.database.observe_commits(lambda: commits.append(True)):
        assert not store.record_companion_configuration(session, current=lambda: True)
        assert not commits
        _consume_claim(context)
        commits.clear()
        assert not store.record_companion_configuration(session, current=lambda: True)
    assert commits
    assert [e.milestone for e in store.onboarding_progress_events()].count("first-capture-ready") == 1


def test_progress_coordinator_start_reconciles_existing_pin(context):
    _approve(context)
    _consume_claim(context)
    store, _, clock, _ = context
    _confirm(context, _await(context))
    with store.database.transaction() as connection:
        connection.execute("DELETE FROM onboarding_progress_outbox WHERE milestone = 'account-bound'")
    coordinator = OnboardingProgressCoordinator(
        lambda: store, lambda _: None, clock=lambda: clock.at
    )

    async def start_and_stop():
        await coordinator.start()
        await coordinator.stop()

    asyncio.run(start_and_stop())
    assert [e.milestone for e in store.onboarding_progress_events()].count("account-bound") == 1


def test_staging_window_never_counts_as_account_bound(context):
    _approve(context)
    _consume_claim(context)
    store, _, clock, _ = context
    awaiting = _await(context)
    getattr(store, "reconcile_onboarding_progress", lambda **kwargs: None)(observed_at=clock.at)
    assert all(e.milestone != "account-bound" for e in store.onboarding_progress_events())
    _confirm(context, awaiting)
    assert [e.milestone for e in store.onboarding_progress_events()].count("account-bound") == 1


def test_reconciliation_requires_exact_installation_key(context):
    _approve(context)
    _consume_claim(context)
    store, _, clock, _ = context
    _confirm(context, _await(context))
    assert [e.milestone for e in store.onboarding_progress_events()].count("account-bound") == 1
    with store.database.transaction() as connection:
        connection.execute("DELETE FROM onboarding_progress_outbox WHERE milestone = 'account-bound'")
        connection.execute("UPDATE installation_key_reference SET installation_key_jkt = 'different'")
    store.reconcile_onboarding_progress(observed_at=clock.at)
    assert all(e.milestone != "account-bound" for e in store.onboarding_progress_events())


@pytest.mark.parametrize("invalid", ["unapplied", "old-generation", "wrong-key", "revoked"])
def test_companion_readiness_requires_current_authority_and_configuration(context, invalid):
    _approve(context)
    _consume_claim(context)
    store, pairing, clock, _ = context
    pin = _confirm(context, _await(context))
    assert [e.milestone for e in store.onboarding_progress_events()].count("account-bound") == 1
    session = pairing.session_authority(pin.pairing_id).binding("authenticated-session")
    if invalid == "old-generation":
        session = replace(session, generation=session.generation + 1)
    elif invalid == "wrong-key":
        with store.database.transaction() as connection:
            connection.execute(
                "UPDATE installation_key_reference SET installation_key_jkt = 'different'"
            )
    elif invalid == "revoked":
        store.revoke(RevocationKey(RevocationScopeType.AGENT_PAIRING,
                                   base64.urlsafe_b64encode(pin.pairing_id).decode().rstrip("=")))
    with pytest.raises(AuthenticationStateError):
        store.record_companion_configuration(session, current=lambda: invalid != "unapplied")
    assert all(e.milestone != "first-capture-ready" for e in store.onboarding_progress_events())


@pytest.mark.parametrize("state", ["pending", "delivered", "refused"])
def test_reconciliation_preserves_existing_outbox_state(context, state):
    _approve(context)
    _consume_claim(context)
    store, pairing, clock, _ = context
    _confirm(context, _await(context))
    assert [e.milestone for e in store.onboarding_progress_events()].count("account-bound") == 1
    before = next(e for e in store.onboarding_progress_events() if e.milestone == "account-bound")
    if state == "delivered":
        assert store.deliver_onboarding_progress(before.event_id, delivered_at=clock.at)
    elif state == "refused":
        assert store.refuse_onboarding_progress(before.event_id, refused_at=clock.at)
    with store.database.read() as connection:
        old = tuple(connection.execute("SELECT * FROM onboarding_progress_outbox WHERE milestone = 'account-bound'").fetchone())
    store.reconcile_onboarding_progress(observed_at=clock.at)
    store.reconcile_onboarding_progress(observed_at=clock.at)
    with store.database.read() as connection:
        new = tuple(connection.execute("SELECT * FROM onboarding_progress_outbox WHERE milestone = 'account-bound'").fetchone())
    assert new == old


def _key_equal(actual, expected):
    if not secrets.compare_digest(actual, expected):
        pytest.fail("protected key mismatch", pytrace=False)


def test_open_requires_current_session_and_approved_account(context):
    _, pairing, _, _ = context
    with pytest.raises(CompanionPairingStateError):
        _open(context, session_id="unknown")
    with pytest.raises(CompanionPairingStateError):
        _open(context)
    assert pairing.highest_generation("brain") is None
    _approve(context)
    opened = _open(context)
    assert opened.installation_grant_reference_id == "installation_grant"
    assert opened.creator_account_binding_reference_id == "creator_account_binding"
    assert opened.opening_principal_id == "operator"


def test_second_claim_cancels_before_offer_and_erases_key(context):
    _approve(context)
    _, pairing, _, _ = context
    opened = _open(context)
    claimed = pairing.claim_request(CHROME)
    assert claimed.version == opened.version + 1
    assert claimed.request_claimed_at is not None
    with pytest.raises(CompanionPairingConflict):
        pairing.claim_request(CHROME)
    cancelled = pairing.window(opened.pairing_id)
    assert cancelled.state is CompanionPairingState.CANCELLED
    assert cancelled.wrapped_brain_noise_private_key is None


@pytest.mark.parametrize("first,other", [(CHROME, EDGE), (EDGE, CHROME)])
def test_the_other_extension_cannot_end_a_claimed_window(context, first, other):
    _approve(context)
    _, pairing, _, _ = context
    opened = _open(context)
    assert opened.extension_id is None
    claimed = pairing.claim_request(first)
    assert claimed.extension_id == first
    with pytest.raises(CompanionPairingConflict):
        pairing.claim_request(other)
    assert pairing.window(opened.pairing_id) == claimed
    assert claimed.state is CompanionPairingState.OPEN and claimed.wrapped_brain_noise_private_key is not None


def test_a_claim_from_before_the_record_is_chromes(context):
    _approve(context)
    store, pairing, _, _ = context
    opened = _open(context)
    with store.database.transaction() as connection:
        connection.execute("UPDATE companion_pairing_windows SET request_claimed_at=opened_at, version=version+1")
    unrecorded = pairing.window(opened.pairing_id)
    assert unrecorded.extension_id == CHROME
    with pytest.raises(CompanionPairingConflict):
        pairing.claim_request(EDGE)
    assert pairing.window(opened.pairing_id) == unrecorded


@pytest.mark.parametrize("paired,other", [(CHROME, EDGE), (EDGE, CHROME)])
def test_a_confirmation_never_replaces_the_pairing_of_the_other_extension(context, paired, other):
    _approve(context)
    store, pairing, _, _ = context
    pin = _confirm(context, _await(context, extension_id=paired))
    awaiting = _await(context, "other", other)
    with pytest.raises(CompanionPairingConflict):
        _confirm(context, awaiting)
    assert pairing.companion_pin(pin.pairing_id) == pin
    assert pairing.window(awaiting.pairing_id) == awaiting
    with store.database.read() as connection:
        assert connection.execute("SELECT COUNT(*) FROM agent_pairings").fetchone()[0] == 1
    pairing.revoke_companion_pin(pin.pairing_id, session_id=context[3].session_id, expected_version=pin.version)
    assert _confirm(context, awaiting).extension_id == other


def test_concurrent_claims_commit_exactly_one_claim_and_cancellation(context):
    _approve(context)
    _, pairing, _, _ = context
    opened = _open(context)

    def claim():
        try:
            pairing.claim_request(CHROME)
            return "claimed"
        except CompanionPairingConflict:
            return "cancelled"

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(lambda _: claim(), range(2))) == [
            "cancelled",
            "claimed",
        ]
    assert pairing.window(opened.pairing_id).state is CompanionPairingState.CANCELLED


def test_admission_consumes_staging_and_cannot_repeat(context):
    _approve(context)
    _, pairing, _, session = context
    awaiting = _await(context)
    pin = _confirm(context, awaiting)
    assert isinstance(pin, CompanionPin)
    assert pin.version == awaiting.version + 1
    assert pin.expires_at == awaiting.expires_at
    assert pairing.window(pin.pairing_id) is None
    reconstructed = CompanionPairingPersistence(context[0]).companion_pin(
        pin.pairing_id
    )
    assert reconstructed == pin
    _key_equal(
        reconstructed.wrapped_brain_noise_private_key,
        b"protected-test-noise-private-key",
    )
    assert isinstance(
        pairing.authorized_record(session.session_id, pin.pairing_id), CompanionPin
    )
    assert pairing.highest_generation("brain") == 1
    with pytest.raises(CompanionPairingCASMismatch):
        _confirm(context, awaiting)
    field = next(
        field
        for field in fields(CompanionPin)
        if field.name == "wrapped_brain_noise_private_key"
    )
    assert not field.repr and not field.compare


def test_new_confirmed_pin_replaces_old_pin_in_same_transaction(context):
    _approve(context)
    _, pairing, _, _ = context
    previous = _confirm(context, _await(context))
    replacement = _confirm(context, _await(context, "second"))
    assert pairing.companion_pin(previous.pairing_id) is None
    assert pairing.companion_pin(replacement.pairing_id) is not None
    assert replacement.generation == previous.generation + 1
    with context[0].database.read() as connection:
        revoked = connection.execute(
            "SELECT protected_brain_noise_static_private_key FROM agent_pairings WHERE revoked_at IS NOT NULL"
        ).fetchall()
        assert len(revoked) == 1 and revoked[0][0] is None


def test_admission_failure_rolls_back_previous_pin_and_staging(context, monkeypatch):
    _approve(context)
    store, pairing, _, _ = context
    previous = _confirm(context, _await(context))
    awaiting = _await(context, "replacement")

    def fail(_connection):
        raise RuntimeError("injected admission write failure")

    monkeypatch.setattr(store, "_increment_authorization_epoch", fail)
    before = pairing.head("creator")
    with pytest.raises(RuntimeError, match="injected"):
        _confirm(context, awaiting)
    assert pairing.head("creator") == before
    assert pairing.companion_pin(previous.pairing_id) is not None
    assert pairing.companion_pin(awaiting.pairing_id) is None
    assert (
        pairing.window(awaiting.pairing_id).state
        is CompanionPairingState.AWAITING_CONFIRMATION
    )


def test_pairing_head_tracks_the_owner_even_without_an_adapter(context):
    store, pairing, clock, session = context
    _approve(context)
    assert pairing.head("another") == (0, None)
    before, _ = pairing.head("creator")
    window = _await(context)
    pending, deadline = pairing.head("creator")
    assert pending > before and deadline == window.expires_at
    _confirm(context, window)
    admitted, _ = pairing.head("creator")
    assert admitted > pending and len(pairing.authorized_pins(session.session_id)) == 1
    with store.database.transaction() as db:
        db.execute("UPDATE agent_pairings SET revoked_at=revoked_at")
        db.execute("SAVEPOINT candidate")
        db.execute("UPDATE agent_pairings SET revoked_at=created_at")
        db.execute("ROLLBACK TO candidate")
        db.execute("RELEASE candidate")
    assert pairing.head("creator")[0] == admitted
    with store.database.transaction() as db:
        db.execute("UPDATE agent_pairings SET revoked_at=created_at")
    revoked = pairing.head("creator")[0]
    assert revoked > admitted and pairing.authorized_pins(session.session_id) == ()
    assert pairing.head("another") == (0, None)
    with store.database.transaction() as db:
        db.execute("UPDATE agent_pairings SET creator_account_id='another'")
    assert pairing.head("creator")[0] > revoked and pairing.head("another")[0] > 0
    old = pairing.head("another")[0]
    with store.database.transaction() as db:
        columns = [row[1] for row in db.execute("PRAGMA table_info(agent_pairings)")]
        select = ", ".join("'creator'" if name == "creator_account_id" else name for name in columns)
        db.execute(f"INSERT OR REPLACE INTO agent_pairings SELECT {select} FROM agent_pairings")
    assert pairing.head("another")[0] > old


def test_pairing_commit_precedes_cleanup_and_survives_failed_wake(context, monkeypatch):
    store, pairing, _, _ = context
    _approve(context)
    calls = []

    def wake():
        calls.append(True)
        raise RuntimeError("consumer closed")

    with store.database.observe_commits(wake):
        window = _open(context)
        assert pairing.window(window.pairing_id) is not None
    assert calls == [True]

    def fail():
        if calls == [True, True]:
            raise RuntimeError("cleanup")

    with store.database.observe_commits(wake), monkeypatch.context() as cleanup:
        with pytest.raises(RuntimeError, match="cleanup"), store.database.transaction() as db:
            db.execute("DELETE FROM companion_pairing_windows")
            cleanup.setattr(store.database, "_restrict_permissions", fail)
    assert calls == [True, True] and pairing.window(window.pairing_id) is None


def test_pairing_head_persists_expiry_and_deletion(context):
    store, pairing, clock, session = context
    _approve(context)
    window = _open(context)
    before, deadline = pairing.head("creator")
    assert deadline == window.expires_at
    clock.at = deadline
    after = pairing.head("creator")[0]
    assert after > before and pairing.window(window.pairing_id).state is CompanionPairingState.EXPIRED
    assert pairing.head("creator")[0] == after
    with store.database.transaction() as db:
        db.execute("DELETE FROM companion_pairing_windows")
    reopened = CompanionPairingPersistence(SQLiteAuthenticationStore(store.database.path, clock=clock))
    assert reopened.head("creator")[0] > after
    assert reopened.authorized_pins(session.session_id) == ()


def test_pairing_head_grants_and_installed_catalog(context):
    from app.persistence.companion_pairing import PAIRING_RESOURCE

    store, pairing, clock, _ = context
    _approve(context)
    initial = pairing.head("creator")[0]
    _open(context)
    opened = pairing.head("creator")[0]
    pairing.claim_request(CHROME)
    claimed = pairing.head("creator")[0]
    assert claimed > opened > initial
    with store.database.transaction() as db:
        db.execute("DELETE FROM companion_pairing_windows")
    assert pairing.head("creator")[0] > claimed
    _confirm(context, _await(context, "again"))
    with store.database.read() as db:
        triggers = {(row[0], row[1].split('AFTER ')[1].split()[0])
                    for row in db.execute("SELECT tbl_name,sql FROM sqlite_master WHERE type='trigger' "
                                          "AND name LIKE 'pairing_head_%' AND sql LIKE '%AFTER %'")}
    assert triggers == {(table, verb) for table in PAIRING_RESOURCE['tables']
                        for verb in ('INSERT', 'UPDATE', 'DELETE')}
    assert PAIRING_RESOURCE['channel'] == 'companion.state'
    assert {'companion_pairing_windows', 'agent_pairings', 'agent_pairing_grants',
            'authorized_account_bindings', 'verified_grant_references'} <= set(PAIRING_RESOURCE['tables'])
    with store.database.transaction() as db:
        db.execute("PRAGMA defer_foreign_keys=ON")
        def revision():
            return db.execute("SELECT revision FROM pairing_heads WHERE creator_account_id='creator'").fetchone()[0]
        for table in PAIRING_RESOURCE["tables"]:
            if table == "companion_pairing_windows":
                continue
            db.execute("SAVEPOINT dependency")
            db.execute(f"CREATE TEMP TABLE saved AS SELECT * FROM {table}")
            initial = revision()
            db.execute(f"DELETE FROM {table}")
            deleted = revision()
            assert deleted > initial, (table, "delete")
            db.execute(f"INSERT INTO {table} SELECT * FROM saved")
            assert revision() > deleted, (table, "insert")
            db.execute("ROLLBACK TO dependency")
            db.execute("RELEASE dependency")
        for table, assignment in (
            ("agent_pairings", "companion_window_expires_at=created_at"),
            ("agent_pairings", "companion_window_version=companion_window_version+1"),
            ("agent_pairings", "companion_confirmation_method=NULL"),
            ("agent_pairings", "pairing_id=pairing_id||'x'"),
            ("agent_pairings", "creator_account_id='changed'"),
            ("agent_pairings", "pairing_generation=pairing_generation+1"),
            ("agent_pairings", "confirmed_at=NULL"),
            ("agent_pairings", "revoked_at=created_at"),
            ("agent_pairings", "protected_brain_noise_static_private_key=NULL"),
            ("agent_pairings", "installation_id='changed'"),
            ("agent_pairing_grants", "grant_reference_id=grant_reference_id||'x'"),
            ("authorized_account_bindings", "revoked_at=authorized_at"),
            ("authorized_account_binding_grants", "grant_reference_id=grant_reference_id||'x'"),
            ("verified_grant_references", "revoked_at=valid_from"),
            *(("verified_grant_references", f"{field}={field}||'x'") for field in
              ("issuer", "subject", "verified_at", "organization_id", "installation_key_id", "installation_key_jkt")),
        ):
            db.execute("SAVEPOINT dependency")
            initial = revision()
            db.execute(f"UPDATE {table} SET {assignment}")
            assert revision() > initial, (table, assignment)
            db.execute("ROLLBACK TO dependency")
            db.execute("RELEASE dependency")
    before = pairing.head("creator")[0]
    with store.database.transaction() as db:
        db.execute("UPDATE verified_grant_references SET expires_at=? WHERE reference_id='installation_grant'",
                   ((clock.at + timedelta(minutes=2)).isoformat(timespec='microseconds'),))
    changed, deadline = pairing.head("creator")
    assert changed > before and deadline == clock.at + timedelta(minutes=2)
    clock.at = deadline
    expired = pairing.head("creator")[0]
    assert expired > changed and pairing.head("creator")[0] == expired
    with store.database.transaction() as db:
        db.execute("DELETE FROM agent_pairing_grants")
    assert pairing.head("creator")[0] > expired
    assert pairing.head("another") == (0, None)


@pytest.mark.parametrize(
    "scope,identifier",
    [
        (RevocationScopeType.BRIDGE_SESSION, None),
        (RevocationScopeType.VERIFIED_GRANT, "installation_grant"),
        (RevocationScopeType.CREATOR_ACCOUNT, "creator"),
        (RevocationScopeType.INSTALLATION, "brain"),
    ],
)
def test_revocation_fences_pending_admission(context, scope, identifier):
    _approve(context)
    store, pairing, _, session = context
    awaiting = _await(context)
    store.revoke(RevocationKey(scope, identifier or session.session_id))
    with pytest.raises(CompanionPairingCASMismatch):
        _confirm(context, awaiting)
    assert pairing.companion_pin(awaiting.pairing_id) is None
    assert pairing.window(awaiting.pairing_id).wrapped_brain_noise_private_key is None


def test_expiry_fences_confirmation_and_first_claim(context):
    _approve(context)
    _, pairing, clock, _ = context
    awaiting = _await(context)
    clock.at = awaiting.expires_at
    with pytest.raises(CompanionPairingStateError):
        _confirm(context, awaiting)
    with pytest.raises(CompanionPairingConflict):
        pairing.claim_request(CHROME)
    assert pairing.window(awaiting.pairing_id).state is CompanionPairingState.EXPIRED


def test_late_socket_abort_erases_just_admitted_pin(context):
    _approve(context)
    _, pairing, _, _ = context
    pin = _confirm(context, _await(context))
    assert pairing.abort_candidate(pin.pairing_id)
    assert not pairing.abort_candidate(pin.pairing_id)
    assert pairing.companion_pin(pin.pairing_id) is None
    assert pairing.highest_generation("brain") == 1


def test_legacy_plaintext_auth_cannot_activate_or_challenge_companion_pin(context):
    _approve(context)
    store, pairing, clock, session = context
    pin = _confirm(context, _await(context))
    identifier = base64.urlsafe_b64encode(pin.pairing_id).decode().rstrip("=")
    active = store.read_bridge_session(session.session_value)
    assert not store.activate_agent_pairing(active.policy, identifier)
    with pytest.raises(AuthenticationStateError):
        store.issue_agent_challenge(
            AgentChallengeBinding(
                "agent:agent",
                identifier,
                "POST",
                "/agent/auth/challenge",
                "a" * 64,
                TicketPurpose.AGENT_CONFIG,
                "agent",
                "creator",
                identifier,
                "brain",
            ),
            expires_at=clock.at + timedelta(seconds=10),
        )


def test_authorized_cancel_checks_session_and_cas(context):
    _approve(context)
    _, pairing, _, session = context
    window = _await(context)
    with pytest.raises(CompanionPairingStateError):
        pairing.cancel_authorized_window(
            window.pairing_id, expected_version=window.version, session_id="unknown"
        )
    with pytest.raises(CompanionPairingCASMismatch):
        pairing.cancel_authorized_window(
            window.pairing_id,
            expected_version=window.version + 1,
            session_id=session.session_id,
        )
    declined = pairing.cancel_authorized_window(
        window.pairing_id,
        expected_version=0,
        session_id=session.session_id,
        decline=True,
    )
    assert declined.state is CompanionPairingState.DECLINED
    with pytest.raises(CompanionPairingCASMismatch):
        _confirm(context, window)


def test_opening_session_revocation_clears_unoffered_candidate(context):
    _approve(context)
    store, pairing, _, session = context
    window = _open(context)
    store.revoke(RevocationKey(RevocationScopeType.BRIDGE_SESSION, session.session_id))
    assert pairing.window(window.pairing_id).state is CompanionPairingState.REVOKED
    assert pairing.window(window.pairing_id).wrapped_brain_noise_private_key is None


@pytest.mark.parametrize(
    "scope,identifier",
    [
        (RevocationScopeType.CREATOR_ACCOUNT, "creator"),
        (RevocationScopeType.INSTALLATION, "brain"),
        (RevocationScopeType.INSTALLATION, "agent"),
        (RevocationScopeType.PRINCIPAL, "operator"),
        (RevocationScopeType.PRINCIPAL, "agent:agent"),
    ],
)
def test_scoped_revocation_erases_admitted_noise_key(context, scope, identifier):
    _approve(context)
    store, pairing, _, _ = context
    pin = _confirm(context, _await(context))
    store.revoke(RevocationKey(scope, identifier))
    assert pairing.companion_pin(pin.pairing_id) is None
    with store.database.read() as connection:
        row = connection.execute(
            "SELECT revoked_at, protected_brain_noise_static_private_key FROM agent_pairings"
        ).fetchone()
        assert row["revoked_at"] is not None
        assert row["protected_brain_noise_static_private_key"] is None


def test_revoke_pin_requires_current_bridge_authority(context):
    _approve(context)
    _, pairing, _, session = context
    pin = _confirm(context, _await(context))
    with pytest.raises(CompanionPairingStateError):
        pairing.revoke_companion_pin(pin.pairing_id, session_id="unknown")
    with pytest.raises(CompanionPairingCASMismatch):
        pairing.revoke_companion_pin(
            pin.pairing_id,
            session_id=session.session_id,
            expected_version=pin.version - 1,
        )
    assert pairing.companion_pin(pin.pairing_id) is not None
    assert pairing.revoke_companion_pin(
        pin.pairing_id, session_id=session.session_id, expected_version=pin.version
    )
    assert pairing.companion_pin(pin.pairing_id) is None


def test_grant_refresh_does_not_delete_long_lived_pin(context):
    _approve(context)
    store, pairing, clock, _ = context
    pin = _confirm(context, _await(context))
    replacement = _grant(clock, "installation_grant", "-replacement")
    store.replace_verified_grant("installation_grant", replacement)
    reconstructed = pairing.companion_pin(pin.pairing_id)
    assert reconstructed is not None
    _key_equal(
        reconstructed.wrapped_brain_noise_private_key,
        pin.wrapped_brain_noise_private_key,
    )


def test_offer_cannot_replace_frozen_grants(context):
    _approve(context)
    store, pairing, clock, _ = context
    _open(context)
    window = pairing.claim_request(CHROME)
    replacement = _grant(clock, "creator_account_binding", "-another")
    store.record_verified_grant(replacement)
    with pytest.raises(CompanionPairingGrantUnavailable):
        pairing.offer_window(
            window.pairing_id,
            expected_version=window.version,
            agent_installation_id="agent",
            agent_identity_jwk='{"kty":"EC"}',
            agent_identity_thumbprint="agent-thumbprint",
            agent_noise_public_key=b"a" * 32,
            agent_nonce=b"q" * 32,
            pairing_digest=b"p" * 32,
            grant_digest=b"g" * 32,
            installation_grant_reference_id=window.installation_grant_reference_id,
            creator_account_binding_reference_id=replacement.reference_id,
            offered_at=clock.at,
        )
    unchanged = pairing.window(window.pairing_id)
    assert unchanged.version == window.version
    assert unchanged.creator_account_binding_reference_id == "creator_account_binding"


def test_admission_rejects_an_already_revoked_agent_installation(context):
    _approve(context)
    store, pairing, _, _ = context
    store.revoke(RevocationKey(RevocationScopeType.INSTALLATION, "agent"))
    awaiting = _await(context)
    with pytest.raises(CompanionPairingStateError):
        _confirm(context, awaiting)
    assert pairing.companion_pin(awaiting.pairing_id) is None


def test_opening_session_expiry_fences_offer_even_with_live_window(context):
    _approve(context)
    store, pairing, clock, _ = context
    short_session = store.issue_bridge_session(
        BridgeSessionIssue(
            "credential",
            "operator",
            "creator",
            "operator",
            clock.at + timedelta(seconds=1),
            ("installation_grant", "creator_account_binding", "membership_snapshot"),
        )
    )
    window = _open(context, session_id=short_session.session_id)
    clock.at += timedelta(seconds=2)
    with pytest.raises(CompanionPairingStateError):
        pairing.claim_request(CHROME)
    assert pairing.window(window.pairing_id).version == window.version


def test_session_expiry_during_signing_fences_offer_commit(context):
    _approve(context)
    store, pairing, clock, _ = context
    short_session = store.issue_bridge_session(
        BridgeSessionIssue(
            "credential",
            "operator",
            "creator",
            "operator",
            clock.at + timedelta(seconds=1),
            ("installation_grant", "creator_account_binding", "membership_snapshot"),
        )
    )
    _open(context, session_id=short_session.session_id)
    window = pairing.claim_request(CHROME)
    clock.at += timedelta(seconds=2)
    with pytest.raises(CompanionPairingStateError):
        pairing.offer_window(
            window.pairing_id,
            expected_version=window.version,
            agent_installation_id="agent",
            agent_identity_jwk='{"kty":"EC"}',
            agent_identity_thumbprint="agent-thumbprint",
            agent_noise_public_key=b"a" * 32,
            agent_nonce=b"q" * 32,
            pairing_digest=b"p" * 32,
            grant_digest=b"g" * 32,
            installation_grant_reference_id=window.installation_grant_reference_id,
            creator_account_binding_reference_id=window.creator_account_binding_reference_id,
            offered_at=clock.at,
        )
    assert pairing.window(window.pairing_id).version == window.version


@pytest.mark.parametrize("after_open", [False, True], ids=["opening", "admission"])
def test_pairing_binds_approved_organization(context, after_open):
    _approve(context)
    store, pairing, _, _ = context
    awaiting = _await(context) if after_open else None
    with store.database.transaction() as connection:
        connection.execute(
            "UPDATE provisioning_candidates SET organization_id = 'another-organization' "
            "WHERE association_request_id = 'association'"
        )
    with pytest.raises(CompanionPairingStateError):
        if after_open:
            _confirm(context, awaiting)
        else:
            _open(context)
    if awaiting is not None:
        assert pairing.companion_pin(awaiting.pairing_id) is None
    else:
        assert pairing.highest_generation("brain") is None


@pytest.mark.parametrize(
    "requested", [False, True], ids=["no-agent", "awaiting-confirmation"]
)
@pytest.mark.parametrize("current", [False, True])
def test_authorized_status_expires_and_clears_candidate_without_socket_polling(
    context, requested, current
):
    _approve(context)
    _, pairing, clock, session = context
    window = _await(context) if requested else _open(context)
    clock.at = window.expires_at
    expired = pairing.authorized_record(session.session_id, None if current else window.pairing_id)
    assert expired.state is CompanionPairingState.EXPIRED
    assert expired.version == window.version + 1
    assert expired.wrapped_brain_noise_private_key is None
    assert pairing.window(window.pairing_id).state is CompanionPairingState.EXPIRED


def test_authorized_pin_inventory_requires_current_session_and_omits_revoked(context):
    _approve(context)
    _, pairing, _, session = context
    pin = _confirm(context, _await(context))
    with pytest.raises(CompanionPairingStateError):
        pairing.authorized_pins("unknown")
    assert [
        item.pairing_id for item in pairing.authorized_pins(session.session_id)
    ] == [pin.pairing_id]
    pairing.revoke_companion_pin(pin.pairing_id, session_id=session.session_id)
    assert pairing.authorized_pins(session.session_id) == ()


@pytest.mark.parametrize("column", ["creator_account_id", "installation_id"])
def test_authorized_pin_inventory_and_revoke_do_not_cross_account_or_installation(
    context, column
):
    _approve(context)
    store, pairing, _, session = context
    pin = _confirm(context, _await(context))
    # Simulate another account/installation's independently admitted row.
    with store.database.transaction() as connection:
        connection.execute(
            f"UPDATE agent_pairings SET {column} = ?", ("another-scope",)
        )
    assert pairing.authorized_pins(session.session_id) == ()
    with pytest.raises(CompanionPairingStateError):
        pairing.revoke_companion_pin(pin.pairing_id, session_id=session.session_id)

def test_recover_only_opening_session_window(context):
    _, owner, _, session = context
    _approve(context)
    pending = _await(context)
    with pytest.raises(CompanionPairingStateError):
        owner.authorized_record("other-session", None)
    assert owner.authorized_record(session.session_id, None) == pending
    _confirm(context, pending)
    with pytest.raises(CompanionPairingStateError):
        owner.authorized_record(session.session_id, None)

@pytest.mark.parametrize("column", [
    "confirmation_session_id", "confirmation_principal_id", "pairing_digest", "principal_id",
    "agent_installation_id", "companion_organization_id", "companion_installation_key_id",
    "companion_installation_key_jkt", "external_issuer", "external_subject",
])
def test_confirmation_session_restores_eligibility_at_commit(context, column):
    store, _, _, _ = context
    _approve(context)
    _confirm(context, _await(context))
    with store.database.transaction() as db:
        original = db.execute(f"SELECT {column} FROM agent_pairings").fetchone()[0]
        replacement = None if column.startswith("confirmation") or column == "pairing_digest" else "other"
        db.execute(f"UPDATE agent_pairings SET {column}=?", (replacement,))
    _consume_claim(context)
    def count():
        return sum(event.milestone == "account-bound" for event in store.onboarding_progress_events())
    assert count() == 0
    with store.database.transaction() as db:
        db.execute(f"UPDATE agent_pairings SET {column}=?", (original,))
    assert count() == 1

def test_pin_inventory_reads_once_while_another_writer_is_active(context, monkeypatch):
    _approve(context)
    _, pairing, _, session = context
    pin = _confirm(context, _await(context))
    observed = []
    check = pairing.authentication._require_session_current

    def counted(connection, *args):
        observed.append(connection.execute("PRAGMA query_only").fetchone()[0])
        return check(connection, *args)

    monkeypatch.setattr(pairing.authentication, "_require_session_current", counted)
    monkeypatch.setattr(pairing.database, "busy_timeout_ms", 0)
    with pairing.database.transaction():
        pins = pairing.authorized_pins(session.session_id)
    assert [item.pairing_id for item in pins] == [pin.pairing_id]
    assert observed == [1]
