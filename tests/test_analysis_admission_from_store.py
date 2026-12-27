"""Analysis is admitted from the stored authority alone, whatever else the store is changing."""

import hashlib
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.persistence.auth import RevocationKey, RevocationScopeType, SQLiteAuthenticationStore
from app.security.analysis_authorization import (
    creator_rebuild_policy, current_analysis_readiness, require_stored_analysis_run,
)
from app.security.runtime_policy import AuthContext, RuntimeAuthorizationDenied
from tests.kept_connections import connections_kept
from tests.test_analysis_restart_offline import ACCOUNT, NOW, PRINCIPAL, _seed_durable_authority
from tests.test_analytics_rebuild_admission import creator_session

pytestmark = pytest.mark.ci_tier("integration")

SCOPE = ("organization_id", "installation_id", "installation_key_id", "installation_key_jkt")


@pytest.fixture
def seeded(tmp_path):
    path = tmp_path / "auth.sqlite3"
    _seed_durable_authority(path)
    store = SQLiteAuthenticationStore(path)
    return SimpleNamespace(path=path, store=store, session=creator_session(store))


def write(statement, *parameters):
    def change(store):
        with store.database.transaction() as db:
            db.execute(statement, parameters)
            store._increment_authorization_epoch(db)
    return change


lock = write("UPDATE desktop_access_lock SET generation=generation+1, locked=1")
unlock = write("UPDATE desktop_access_lock SET locked=0")


def revoke_grant(store):
    reference = store.authorized_account_bindings()[0].grant_reference_ids[0]
    store.revoke(RevocationKey(RevocationScopeType.VERIFIED_GRANT, reference))


def admitted(ask, store, session):
    """Whether one of the three ways in admits analysis now."""
    if ask == "readiness":
        answer = current_analysis_readiness(store, AuthContext(PRINCIPAL, ACCOUNT, "agent"))
        return answer.analysis_admission == "admitted"
    try:
        policy = creator_rebuild_policy(store, session) if ask == "rebuild" else require_stored_analysis_run(store, ACCOUNT)
    except RuntimeAuthorizationDenied:
        return False
    return policy.commercial_authority is not None


@contextmanager
def before_statement(store, number, change):
    """Commit one change right before the numbered statement of an answer."""
    snapshot, seen = store.database.read_snapshot, [0]

    def trace(statement):
        seen[0] += 1
        if seen[0] == number:
            change()

    @contextmanager
    def traced(**options):
        # Trace the answer itself. Connection setup happens before the snapshot is handed out
        # and a reused connection may have opened long before this request.
        with snapshot(**options) as connection:
            connection.set_trace_callback(trace)
            try:
                yield connection
            finally:
                connection.set_trace_callback(None)

    store.database.read_snapshot = traced
    try:
        yield seen
    finally:
        del store.database.read_snapshot


def moments(ask, seeded):
    """The number of each statement of an undisturbed answer."""
    with before_statement(seeded.store, 0, None) as seen:
        assert admitted(ask, seeded.store, seeded.session)
    assert seen[0] > 10
    return range(1, seen[0] + 1)


EVERY_WAY_IN = pytest.mark.parametrize("ask", ["analysis", "readiness", "rebuild"])


@EVERY_WAY_IN
def test_another_session_closing_at_any_moment_of_an_answer_refuses_nothing(seeded, ask):
    other = SQLiteAuthenticationStore(seeded.path)
    for number in moments(ask, seeded):
        before = seeded.store.read_epoch()
        with before_statement(seeded.store, number, lambda: other.close_companion_session("another-session")):
            assert admitted(ask, seeded.store, seeded.session), number
        assert seeded.store.read_epoch() != before


@EVERY_WAY_IN
@pytest.mark.parametrize("reuse", [False, True])
def test_a_lock_during_an_answer_refuses_the_next_one(seeded, ask, reuse):
    other = SQLiteAuthenticationStore(seeded.path)
    with connections_kept() if reuse else nullcontext():
        for number in moments(ask, seeded):
            with before_statement(seeded.store, number, lambda: lock(other)):
                # SQLite pins this snapshot on its first read. A lock before that read
                # is visible now. A later one is visible from the next answer.
                assert admitted(ask, seeded.store, seeded.session) == (number > 1), number
            assert not admitted(ask, seeded.store, seeded.session), number
            unlock(other)
            assert admitted(ask, seeded.store, seeded.session)


@EVERY_WAY_IN
def test_an_answer_never_mixes_the_state_before_and_after_a_change(seeded, ask):
    """Grants and licence move together, so each state admits and a mix of the two doesn't."""
    other = SQLiteAuthenticationStore(seeded.path)

    def move(number):
        with other.database.transaction() as db:
            for table in ("verified_grant_references", "capability_license_references"):
                db.execute(f"UPDATE {table} SET organization_id=?", (f"organization-{number}",))
            other._increment_authorization_epoch(db)

    for number in moments(ask, seeded):
        with before_statement(seeded.store, number, lambda: move(number)):
            assert admitted(ask, seeded.store, seeded.session), number


@EVERY_WAY_IN
def test_an_answer_waits_for_no_writer(seeded, ask):
    other = SQLiteAuthenticationStore(seeded.path)
    writer = other.database.connect()

    def change_and_keep_writing():
        other.close_companion_session("another-session")
        writer.execute("BEGIN IMMEDIATE")

    try:
        with before_statement(seeded.store, moments(ask, seeded)[-1], change_and_keep_writing):
            assert admitted(ask, seeded.store, seeded.session)
        assert writer.in_transaction
    finally:
        writer.close()


def test_a_creator_session_that_expires_during_the_answer_is_refused(seeded):
    """The grants stay valid. Whichever look at the clock comes after the expiry, it refuses."""
    store, start, looks = seeded.store, seeded.store._now(), []

    def clock_passing_expiry_at(look):
        looks.clear()

        def clock():
            looks.append(True)
            return start + timedelta(minutes=6 if len(looks) >= look else 0)
        return clock

    store._clock = clock_passing_expiry_at(1000)
    assert admitted("rebuild", store, seeded.session)
    for look in range(1, len(looks) + 1):
        store._clock = clock_passing_expiry_at(look)
        assert not admitted("rebuild", store, seeded.session), look
    store._clock = clock_passing_expiry_at(1)
    assert admitted("analysis", store, None)


@pytest.mark.parametrize("change", [
    lambda store: store.revoke_authorized_account_binding(ACCOUNT),
    revoke_grant,
    write("DELETE FROM capability_license_references"),
    *(write(f"UPDATE capability_license_references SET {field}='another'") for field in SCOPE),
    write("UPDATE capability_license_references SET licensed_major_version=4, fallback_major_versions='[]'"),
], ids=["binding", "grant", "licence", *SCOPE, "version"])
def test_each_missing_part_refuses_every_way_in(seeded, change):
    ways = ("analysis", "readiness", "rebuild")
    assert all(admitted(ask, seeded.store, seeded.session) for ask in ways)
    change(seeded.store)
    assert not any(admitted(ask, seeded.store, seeded.session) for ask in ways)


def test_expired_grants_and_another_account_are_refused(seeded):
    assert admitted("analysis", seeded.store, None)
    later = SQLiteAuthenticationStore(seeded.path, clock=lambda: NOW + timedelta(days=366))
    assert not admitted("analysis", later, None) and not admitted("readiness", later, None)
    with pytest.raises(RuntimeAuthorizationDenied):
        require_stored_analysis_run(seeded.store, "another-account")


def test_a_locked_desktop_refuses_every_way_in_until_it_is_unlocked(seeded):
    store, session = seeded.store, seeded.session
    write("""INSERT INTO account_passkey_authority
             SELECT installation_id, 'localhost', ?, 'subject', installation_key_id, installation_key_jkt, ?, ?,
                    'issuer', organization_id, ?, 1, 'record', NULL, NULL, NULL
             FROM capability_license_references""",
          "creator-rebuild", ACCOUNT, PRINCIPAL, "a" * 64)(store)
    assert all(admitted(ask, store, session) for ask in ("analysis", "readiness", "rebuild"))
    # A creator session that outlived the lock would still be refused.
    with store.database.read() as db:
        open_session = tuple(db.execute("SELECT session_id, revoked_at FROM bridge_sessions").fetchone())
    store.lock_desktop(replace(session, authorization_epoch=store.read_epoch()), lambda: None)
    assert not any(admitted(ask, store, session) for ask in ("analysis", "readiness", "rebuild"))
    write("UPDATE bridge_sessions SET revoked_at=? WHERE session_id=?", *reversed(open_session))(store)
    assert not admitted("rebuild", store, session)

    with store.database.transaction() as db:
        store.unlock_desktop_after_assertion(db, store.desktop_lock_state(db)[0])
    # No message has arrived since.
    assert all(admitted(ask, store, session) for ask in ("analysis", "readiness", "rebuild"))


@pytest.mark.parametrize("field", SCOPE)
def test_a_binding_that_moves_needs_a_licence_for_its_new_scope(seeded, field):
    store = seeded.store
    first = require_stored_analysis_run(store, ACCOUNT)
    licence = store.verified_capability_license(first.commercial_authority.reference_id)
    write(f"UPDATE verified_grant_references SET {field}='another'")(store)
    if field == "installation_id":
        write("UPDATE authorized_account_bindings SET installation_id='another'")(store)
    for _ in range(2):
        with pytest.raises(RuntimeAuthorizationDenied, match="CapabilityLicense authority is required"):
            require_stored_analysis_run(store, ACCOUNT)

    signed = f"licence-for-another-{field}"
    store.record_verified_capability_license(replace(
        licence, **{field: "another"}, reference_id="another-licence", license_id=licence.issuance_id,
        compact_jws=signed, object_digest=hashlib.sha256(signed.encode()).hexdigest(),
    ))
    moved = require_stored_analysis_run(store, ACCOUNT)
    assert moved.commercial_authority.reference_id == "another-licence"
    assert getattr(moved.identity_authority, field) == getattr(moved.commercial_authority, field) == "another"
