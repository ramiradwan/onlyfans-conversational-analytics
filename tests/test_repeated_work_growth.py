"""Doing the same work again leaves every store of the app as large as it was."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import json
from shutil import copyfile
from uuid import uuid4

import pytest

from app.persistence import catchup, history
from app.persistence.auth import (
    AgentChallengeBinding, AgentPairing, BridgeSessionIssue, SQLiteAuthenticationStore, TicketBinding, TicketIssue, TicketPurpose,
    VerifiedGrantReference, WebAuthnChallengeBinding, WebAuthnCredential,
)
from app.persistence.deletion_operations import ManagedDeletionOperations
from app.persistence.factory import open_bridge_repositories
from app.analytics.opaque_refs import account_ref
from app.persistence.retention import CreatorVaultRetention
from app.security.grant_types import VerifiedGrantDenial
from app.security.runtime_policy import AuthContext
from app.services.agent_configuration import (
    BOOTSTRAP_CAPTURE_POLICY, BOOTSTRAP_COMMAND_POLICY, BOOTSTRAP_HISTORY_ACQUISITION_POLICY, AgentConfigurationAuthority,
)
from tests.continuous_analytics_fixture import ACCOUNT, advance, insert_message
from tests.message_analysis_fixture import Account, World, stamp, without_flushing
from tests.test_nlp_canonical_execution import authority_basis, execution, maintenance  # noqa: F401

pytestmark = [pytest.mark.ci_tier("integration")]

# The first count comes after 120 days, when everything that the app keeps for 30 or 90 days has reached its
# full size. The second one comes after another 120 days.
ROUND = timedelta(days=30)
FEW, MANY = 4, 8

# Rows that stay on purpose, with the rule that limits them.
ENDED_BY_RULE = {
    "canonical.analytics_dirty_scopes": "at most 4,096 of an account for each reader, then one row for the whole account",
    "canonical.canonical_change_record": "one row per chat, and one per message changed in the last 20,000 revisions",
    "canonical.canonical_revision_marks": "the last 20,000 revisions of an account",
    "canonical.deletion_barriers": "one row per removed message, chat or person, so that it doesn't come back",
    "canonical.derived_deletion_acknowledgements": "one row per request of a person to remove everything",
    "canonical.managed_deletion_operations": "one row per request of a person to remove everything",
    "canonical.entity_tombstones": "one row per message or chat that the platform removed",
    "canonical.config_documents": "one row for a setting that a person saved, and for one that an app update changed",
    "canonical.ingest_checkpoints": "one row per installation of the extension",
    "canonical.ingest_streams": "one row per installation of the extension",
    "canonical.stream_epochs": "one row per installation of the extension",
}

# Tables without an end yet, each with the activities that make it grow and with what is missing. An entry goes
# when its table stops growing, and a new one needs a decision that the growth may stay for now.
NO_END_YET = {
    "nothing removes a sign-in or a connection of the extension after its expiry": {
        "a_sign_in": """auth.auth_challenges auth.auth_revocation_bindings auth.auth_revocation_state auth.bridge_session_grants
                        auth.bridge_sessions auth.runtime_ticket_grants auth.runtime_tickets""",
        "a_connection_of_the_extension": """auth.auth_challenges auth.auth_revocation_bindings auth.runtime_ticket_grants
                                            auth.runtime_tickets""",
    },
    "nothing removes a grant that a newer one replaced": {
        "a_refreshed_grant": "auth.auth_revocation_state auth.verified_grant_references",
    },
    "the identity of a finished analysis refuses its repetition, and stays when its message goes": {
        "text_analysis": "canonical.knowledge_retired_intents canonical.text_analysis_intents",
    },
}

# Tables that the work below leaves empty, and what ends their rows. A new table belongs in an activity, or here
# with its reason.
NOT_WRITTEN_HERE = {
    "work in progress, removed when it ends": """
        canonical.knowledge_attempts canonical.knowledge_jobs canonical.knowledge_members canonical.knowledge_retiring
        canonical.knowledge_sources canonical.snapshot_chat_records canonical.snapshot_coverage_records
        canonical.snapshot_message_records canonical.text_analysis_preview_capsules
        canonical.text_analysis_preview_outputs inbox.inbox_build
    """,
    "at most one row per message, chat or person, or per different version received of one, removed with it": """
        analysis.message_analysis_missing analysis.nlp_report_findings analysis.nlp_subject_senders
        analysis.nlp_subject_totals analysis.nlp_subjects canonical.entity_conflicts canonical.message_observations
        canonical.participant_deletion_chat_scopes
    """,
    "one row per account": "analysis.nlp_enrollment_reconciliation analysis.nlp_erasure_state",
    "commands to the extension, which has none that it accepts": """
        canonical.command_result_receipts canonical.command_results canonical.command_transitions canonical.commands
    """,
    "nothing in this version writes it": """
        canonical.canonical_change_unpublished canonical.knowledge_contributions
        canonical.launcher_bootstrap_consumptions canonical.launcher_session_handoffs
    """,
    "no part of the app calls its writer, and a restore only keeps the rows that are there": "canonical.analysis_exclusions",
    "a licence on its way or a model being installed, removed when it arrived or ended": """
        auth.capability_license_pending_deliveries auth.nlp_dependency_operations
    """,
    "a step of a person's setup, browser sign-in or recovery, removed by a later step or after its expiry": """
        auth.desktop_account_passkey_attempts auth.desktop_activation_reconciliations
        auth.desktop_activation_review_replacements auth.desktop_activation_sources auth.desktop_admission_entries
        auth.desktop_admission_sessions auth.desktop_authentication_closures auth.desktop_authentication_commands
        auth.desktop_authentication_projections auth.desktop_browser_ceremonies auth.desktop_browser_ceremony_replacements
        auth.desktop_browser_ceremony_successors auth.desktop_browser_observations auth.desktop_browser_task_dispatches
        auth.desktop_browser_tasks auth.desktop_decision_projections auth.desktop_pairing_operations
        auth.desktop_presentations auth.desktop_setup_operations auth.first_enrollment_contexts
        auth.installation_authority_recoveries auth.installation_continuation_contexts
        auth.onboarding_initial_replacement_identities auth.onboarding_initial_replacement_recoveries
        auth.onboarding_journeys auth.onboarding_native_selection_receipts auth.onboarding_presentation_retirements
        auth.onboarding_presentation_sessions auth.onboarding_source_preparations auth.onboarding_source_prepared_receipts
        auth.onboarding_source_replacement_outcomes auth.onboarding_source_replacement_reconciliations
        auth.onboarding_source_replacement_reservations auth.onboarding_transfer_intents auth.onboarding_transfer_proofs
        auth.onboarding_transfer_relays auth.onboarding_uncertain_receipts auth.onboarding_workspace_recovery
        auth.pending_pairing_progress auth.protected_recovery_authentication_children
        auth.protected_recovery_browser_dispatches auth.protected_recovery_ceremonies
        auth.protected_recovery_desktop_admissions auth.provisioning_browser_sessions
        auth.runtime_activation_workspace_receipts
    """,
}

# Tables whose rows stay, with the action of a person that writes them. Two lose a row in one case: a confirmed
# pairing removes its window, and a replaced redemption without an answer leaves the journal. The app adds no row
# by itself. A table that it writes by itself belongs in an activity.
WRITTEN_BY_A_PERSON = {
    "sets up the app and chooses the account": """
        auth.authorized_account_binding_grants auth.authorized_account_bindings auth.desktop_browser_progress
        auth.desktop_setup_journeys auth.installation_key_reference auth.lost_enrollment_evidence
        auth.onboarding_progress_outbox auth.provisioning_candidates auth.provisioning_claim_submissions
    """,
    "pairs the extension, or starts to and doesn't confirm it": """
        auth.companion_pairing_generations auth.companion_pairing_windows
    """,
    "registers a passkey for the account": "auth.account_passkey_authority auth.account_passkey_trust_sequence",
    "redeems a licence": """
        auth.capability_license_activation_deliveries auth.capability_license_redemption_journal
        auth.capability_license_references
    """,
    "asks for a preview or a licence of text analysis, or for a lost one again": """
        auth.authoritative_pair auth.text_analysis_deliveries auth.text_analysis_native_acquisitions
        auth.text_analysis_reissue_operations auth.text_analysis_release_identities canonical.authoritative_pair
        canonical.text_analysis_preview_admissions
    """,
    "prepares or confirms a preview": "canonical.text_analysis_client_intents canonical.text_analysis_preview_requests",
    "turns text analysis on or off, or pauses it": """
        canonical.text_analysis_account_current canonical.text_analysis_enrollment_commands
    """,
}


def rows(stores) -> dict[str, int]:
    counts = {}
    for store, database in stores.items():
        with database.read() as db:
            for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
                counts[f"{store}.{name}"] = db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
    return counts


def assert_no_more_rows(stores, repeat, activity: str) -> None:
    counts = []
    for number in range(1, MANY + 1):
        repeat()
        if number in (FEW, MANY):
            counts.append(rows(stores))
    few, many = counts
    growing = {name for name, count in many.items() if count > few[name] and name not in ENDED_BY_RULE}
    known = {name for activities in NO_END_YET.values() for name in activities.get(activity, "").split()}
    assert growing == known, "\n".join(f"{name}: {few[name]} to {many[name]}" for name in sorted(growing ^ known))


class Desktop:
    """The four stores, written by the app's own code on one clock."""

    def __init__(self, folder, monkeypatch) -> None:
        self.world = World(folder)
        monkeypatch.setattr("app.persistence.history.utc_now", lambda: self.world.now)
        monkeypatch.setattr("app.persistence.history.CHANGE_VIEWS_KEPT", FEW)
        self.history, self.account = self.world.history, self.world.accounts[0]
        bridge = open_bridge_repositories(self.history, folder / "projections.sqlite3")
        self.projection = bridge.projection
        self.configuration = AgentConfigurationAuthority(bridge.configuration, bootstrap_account_id=self.account.name)
        self.authentication = SQLiteAuthenticationStore(folder / "auth.sqlite3", clock=lambda: self.world.now)
        self.stores = dict(canonical=self.world.messages, inbox=bridge.projection_database, analysis=self.world.rows,
                           auth=self.authentication.database)
        for database in (bridge.projection_database, self.authentication.database):
            without_flushing(database)
        self.report_sequence = 0
        self.save_settings("consent-1")
        self.chat = self.world.add_chat(self.account)
        self.history.catchup.admit(self.account.name, installation=str(self.account.key.agent_installation_id),
                                   stream=str(self.account.key.agent_stream_id), supported=True, now=self.world.now)

    def settle(self) -> None:
        """What the app does on its own after a change and once a day."""
        self.projection.catch_up(self.account.name)
        self.world.follow()
        self.world.retention.enforce(self.account.name)
        self.projection.catch_up(self.account.name)
        self.world.follow()

    def save_settings(self, consent: str) -> None:
        account, now = self.account.name, self.world.now
        settings = self.history.update_history_settings(
            account, expected_revision=self.history.history_settings(account)["settings_revision"],
            values=dict(consent_policy_version="history-consent-v1", consent_revision=consent,
                        authorized_platform_creator_id="platform-creator-1", desired_state="running", recent_window_days=30,
                        page_size=100, pages_per_wake=2, request_interval_ms=500, retry_limit=3))
        document = self.configuration.publish(
            account, capture_policy=BOOTSTRAP_CAPTURE_POLICY, command_policy=BOOTSTRAP_COMMAND_POLICY, issued_at=now,
            history_acquisition=BOOTSTRAP_HISTORY_ACQUISITION_POLICY | dict(
                enabled=True, consent_revision=consent, authorized_platform_creator_id="platform-creator-1"))
        self.consent, self.revision = consent, document.config_revision
        self.history.bind_history_config(account, settings_revision=settings["settings_revision"], config_revision=self.revision)
        self.configuration.record_echo(account, self.account.key.agent_installation_id, self.revision)
        self.history.mark_history_config_applied(account, self.revision)

    def observe(self, identifier: str, *evidence: dict) -> None:
        """Evidence of a reading or of a check."""
        for item in evidence:
            result = self.history.commit_delta(self.account.key, self.account.frame("ingest.delta", dict(
                event_id=str(uuid4()), source_seq=self.account.sequence + 1, acquisition_origin="signer",
                change=dict(type="coverage.observed", evidence=dict(generation_id=identifier, **item)))))
            assert result.status == "accepted", result
            self.account.sequence += 1

    def start_reading(self) -> str:
        reading, now = str(uuid4()), stamp(self.world.now)
        self.observe(reading, dict(type="generation.started", as_of=now, authorization_revision=self.consent),
                     dict(type="inventory.member", conversation_id=self.chat))
        return reading

    def complete_reading(self) -> None:
        now = stamp(self.world.now)
        self.observe(self.start_reading(), dict(type="inventory.ended", observed_at=now),
                     dict(type="conversation.history_started", conversation_id=self.chat, earliest_observed_at=None, observed_at=now),
                     dict(type="conversation.head_reconciled", conversation_id=self.chat, reconciled_through=now),
                     dict(type="generation.closed", closed_at=now))

    def report(self, worker: str) -> None:
        self.report_sequence += 1
        requests = "canary_list", "catchup_list", "catchup_messages", "history_list", "history_messages", "identity", "retries"
        self.history.catchup.heartbeat(self.account.name, now=self.world.now)
        self.history.catchup.report(self.account.name, dict(
            worker_instance_id=worker, report_seq=self.report_sequence, observing=True, reason="ok",
            tabs=dict(armed=1, frozen=0, discarded=0), page_socket_open=True, drops_since_last=dict(expired=0, rejected=0),
            requests_since_last=dict.fromkeys(requests, 0), utc_day=self.world.now.date().isoformat(), automatic_pages_today=0,
        ), now=self.world.now)

    def grant(self, kind: str, account: str | None) -> VerifiedGrantReference:
        name, now = f"{kind}-{uuid4()}", self.world.now
        return VerifiedGrantReference(
            reference_id=name, grant_identifier=f"id-{name}", grant_type=kind, grant_digest=sha256(name.encode()).hexdigest(),
            issuer="issuer.example", subject="subject", installation_id="brain-installation-1", creator_account_id=account,
            valid_from=now - timedelta(minutes=1), expires_at=now + timedelta(days=3650), verified_at=now - timedelta(minutes=1))


def a_new_message(desktop: Desktop):
    def repeat():
        desktop.world.add_message(desktop.account, desktop.chat, desktop.world.now, text="Thanks, what does it cost?")
    return repeat


def a_removed_message(desktop: Desktop):
    def repeat():
        world, account = desktop.world, desktop.account
        for remove in (lambda name: world.retention.delete_message(account.name, name),
                       lambda name: world.send(account, dict(type="message.delete", chat_id=desktop.chat, message_id=name))):
            name = world.add_message(account, desktop.chat, world.now)
            desktop.settle()
            remove(name)
    return repeat


def removing_everything(desktop: Desktop):
    def repeat():
        world, account = desktop.world, desktop.account.name
        world.add_message(desktop.account, desktop.chat, world.now)
        operation = str(uuid4())
        world.retention.delete_all(account, provenance="creator_delete:" + operation)
        desktop.projection.catch_up(account)
        operations = ManagedDeletionOperations(world.messages)
        revision, wide = operations.target(account)
        assert operations.acknowledge(account, revision, "absent", json.dumps(dict(
            account_ref=account_ref(account), target_revision=revision, store_identity="absent", account_revision=wide)))
        assert operations.get(account, operation).status == "complete"
        desktop.chat = world.add_chat(desktop.account)
    return repeat


def a_chat_list_that_never_ends(desktop: Desktop):
    return desktop.start_reading


def a_complete_reading(desktop: Desktop):
    return desktop.complete_reading


def another_consent(desktop: Desktop):
    consents = iter(range(2, 1_000))

    def repeat():
        desktop.save_settings(f"consent-{next(consents)}")
        desktop.complete_reading()
    return repeat


def a_message_check(desktop: Desktop):
    worker = str(uuid4())
    desktop.complete_reading()

    def repeat():
        desktop.report(worker)
        ledger, account = desktop.history.catchup, desktop.account.name
        check = ledger.begin(account, dict(request_id=str(uuid4()), worker_instance_id=worker, trigger="alarm",
                                           config_revision=desktop.revision, head_evidence="full", active_check_id=None,
                                           include_owed_chats=True), now=desktop.world.now)
        assert check["result"] == "granted" and check["kind"] == "catch_up", check
        desktop.observe(check["check_id"], dict(
            type="check.chat_reconciled", chat_id=desktop.chat, target_head={}, reached="boundary",
            final_source_seq=desktop.account.sequence))
        desktop.observe(check["check_id"], dict(
            type="check.inventory_closed", strategy="timestamp", scanned=1, changed=1, movers=0, omitted_chat_count=0))
        desktop.observe(check["check_id"], dict(
            type="check.completed", kind="catch_up", pages_read=1, counts=dict(list=1, messages=0, probes=0),
            final_source_seq=desktop.account.sequence))
    return repeat


def a_new_worker(desktop: Desktop):
    def repeat():
        desktop.report(str(uuid4()))
    return repeat


def a_snapshot(desktop: Desktop, **repair):
    """The baseline that the extension sends when it connects with new settings or after an update."""
    def repeat():
        world, account, history = desktop.world, desktop.account, desktop.history
        name, chat = str(uuid4()), dict(record_kind="full", chat_id=desktop.chat, platform_user_id="person-1", display_name="Sample",
                                        updated_at=stamp(world.now))
        for write, document in (
                (history.begin_snapshot, dict(frame_kind="begin", through_seq=account.sequence, chunk_count=1, max_frame_bytes=524288,
                                              record_counts=dict(chats=1, messages=0, coverage_evidence=0), **repair)),
                (history.add_snapshot_chunk, dict(frame_kind="chunk", chunk_index=0, entity_kind="chat",
                                                  records=[dict(tombstone=False, chat=chat)])),
                (history.commit_snapshot, dict(frame_kind="commit", chunk_count=1))):
            result = write(account.key, account.frame("ingest.snapshot", dict(snapshot_id=name, **document)), agent_baseline=True)
            assert result.status == "accepted", result
    return repeat


def a_repair(desktop: Desktop):
    """The snapshot that replaces evidence which the app refused."""
    def repeat():
        account = desktop.account
        account.sequence += 1
        assert desktop.history.require_recovery(account.key, account.sequence, "refused_coverage")
        a_snapshot(desktop, discard_coverage_through_seq=account.sequence)()
    return repeat


def lost_events(desktop: Desktop):
    def repeat():
        desktop.start_reading()
        desktop.world.send(desktop.account, dict(type="delivery.gap", reason="expired",
                                                 discard_coverage_through_seq=desktop.account.sequence + 1))
    return repeat


def a_reinstalled_extension(desktop: Desktop):
    def repeat():
        account, name = Account(str(uuid4())), desktop.account.name
        account.name = account.identity["creator_account_id"] = name
        account.key = replace(account.key, creator_account_id=name)
        desktop.world.connect(account)
    return repeat


def a_sign_in(desktop: Desktop):
    store, now = desktop.authentication, desktop.world.now
    grants = tuple(desktop.grant(kind, account) for kind, account in (
        ("installation_grant", None), ("membership_snapshot", None), ("creator_account_binding", "creator-1")))
    store.record_verified_grants(grants)
    store.register_webauthn_credential(WebAuthnCredential(
        credential_id="credential-1", principal_id="principal-1", external_issuer="issuer.example", external_subject="subject",
        installation_id="brain-installation-1", public_key=b"public-key", signature_count=4, enrolled_at=now))

    def repeat():
        now = desktop.world.now
        binding = WebAuthnChallengeBinding("principal-1", "credential-1", "bridge.localhost", "http://bridge.localhost")
        challenge = store.issue_webauthn_challenge(binding, expires_at=now + timedelta(minutes=1))
        assert store.consume_webauthn_challenge(challenge.value, binding)
        session = store.issue_bridge_session(BridgeSessionIssue(
            credential_id="credential-1", principal_id="principal-1", creator_account_id="creator-1", role="creator",
            expires_at=now + timedelta(hours=1), grant_reference_ids=tuple(grant.reference_id for grant in grants)))
        ticket = store.issue_ticket(TicketIssue(
            purpose=TicketPurpose.BRIDGE_WEBSOCKET, principal_id="principal-1", role="creator", creator_account_id="creator-1",
            parent_session_id=session.session_id, expected_bridge_session_id=session.session_id,
            expected_agent_installation_id=None, expires_at=now + timedelta(minutes=2)))
        assert store.consume_ticket(ticket.value, TicketBinding(
            purpose=TicketPurpose.BRIDGE_WEBSOCKET, creator_account_id="creator-1", role="creator",
            expected_bridge_session_id=session.session_id, expected_agent_installation_id=None))
    return repeat


def a_connection_of_the_extension(desktop: Desktop):
    store, now = desktop.authentication, desktop.world.now
    grants = desktop.grant("installation_grant", None), desktop.grant("creator_account_binding", "creator-1")
    store.record_verified_grants(grants)
    pairing = AgentPairing(
        pairing_id="pairing-1", key_id="agent-key-1", principal_id="principal-1", creator_account_id="creator-1",
        agent_installation_id="agent-installation-1", external_issuer="issuer.example", external_subject="subject",
        installation_id="brain-installation-1", public_key=b"agent-public-key", key_fingerprint="fingerprint-1", created_at=now,
        grant_reference_ids=tuple(grant.reference_id for grant in grants))
    store.register_agent_pairing(pairing)
    assert store.activate_agent_pairing(store.build_runtime_policy(AuthContext("principal-1", "creator-1", "agent")), "pairing-1")

    def repeat():
        now = desktop.world.now
        binding = AgentChallengeBinding(
            principal_id="principal-1", pairing_id="pairing-1", request_method="GET", request_path="/api/v1/agent/config",
            request_body_digest="body-digest", ticket_purpose=TicketPurpose.AGENT_WEBSOCKET,
            agent_installation_id="agent-installation-1", creator_account_id="creator-1", key_id="agent-key-1",
            brain_audience="brain-installation-1")
        challenge = store.issue_agent_challenge(binding, expires_at=now + timedelta(minutes=1))
        assert store.consume_agent_challenge(challenge.value, binding)
        ticket = store.issue_ticket(TicketIssue(
            purpose=TicketPurpose.AGENT_WEBSOCKET, principal_id="principal-1", role="agent", creator_account_id="creator-1",
            parent_pairing_id="pairing-1", expected_agent_installation_id="agent-installation-1",
            expires_at=now + timedelta(minutes=1)))
        assert store.consume_ticket(ticket.value, TicketBinding(
            purpose=TicketPurpose.AGENT_WEBSOCKET, creator_account_id="creator-1", role="agent",
            expected_agent_installation_id="agent-installation-1"))
    return repeat


def version_7() -> str:
    value = str(uuid4())
    return f"{value[:14]}7{value[15:]}"


def a_withdrawn_grant(desktop: Desktop):
    """The service refuses the same grant at each refresh."""
    grant = desktop.grant("creator_account_binding", "creator-2")
    grant = replace(grant, grant_identifier=version_7(), organization_id="organization-1")
    desktop.authentication.record_verified_grant(grant)

    def repeat():
        now = int(desktop.world.now.timestamp())
        desktop.authentication.apply_hosted_grant_denial(grant, VerifiedGrantDenial(
            denial_jti=version_7(), grant_type=grant.grant_type, revoked_jti=grant.grant_identifier, issued_at=now,
            expires_at=now + 600, effective_at=now, reason_code="revoked", evidence_sha256=sha256(b"denial").hexdigest()))
    return repeat


def a_refreshed_grant(desktop: Desktop):
    current = [desktop.grant("installation_grant", None)]
    desktop.authentication.record_verified_grants(current)

    def repeat():
        current.append(desktop.grant("installation_grant", None))
        desktop.authentication.replace_verified_grant(current[-2].reference_id, current[-1])
    return repeat


ACTIVITIES = (a_new_message, a_removed_message, removing_everything, a_chat_list_that_never_ends, a_complete_reading,
              another_consent, a_message_check, a_new_worker, a_snapshot, a_repair, lost_events, a_reinstalled_extension,
              a_sign_in, a_connection_of_the_extension, a_refreshed_grant, a_withdrawn_grant)


@pytest.fixture
def desktop(tmp_path, analytics_schema, auth_schema, monkeypatch):
    for source, name in zip((*analytics_schema, auth_schema), ("canonical", "projections", "analytics-projections", "auth")):
        copyfile(source, tmp_path / f"{name}.sqlite3")
    value = Desktop(tmp_path, monkeypatch)
    with value.world.opened():
        yield value


@pytest.mark.parametrize("activity", ACTIVITIES, ids=lambda activity: activity.__name__)
def test_the_same_work_again_leaves_no_more_rows(desktop, activity):
    repeat = activity(desktop)

    def round_of_work():
        desktop.world.now += ROUND
        repeat()
        desktop.settle()
    assert_no_more_rows(desktop.stores, round_of_work, activity.__name__)


# What an activity leaves behind when nothing clears it, and the limit of one clearing.
CLEARED = {
    a_new_message: ("REPLAYED_ROWS_REMOVED", "projection_work projection_activation_intents"),
    a_chat_list_that_never_ends: ("READING_ROWS_REMOVED", "coverage_generations coverage_members"),
    a_message_check: ("CHECKS_REMOVED", "message_checks message_check_chats"),
}


@pytest.mark.parametrize("activity", CLEARED, ids=lambda activity: activity.__name__)
def test_normal_work_clears_what_an_earlier_version_kept(desktop, monkeypatch, activity):
    (constant, names), repeat = CLEARED[activity], activity(desktop)
    module = catchup if activity is a_message_check else history
    tables = [f"canonical.{name}" for name in names.split()]

    def work(limit):
        monkeypatch.setattr(module, constant, limit)
        desktop.world.now += timedelta(hours=1)
        repeat()
        desktop.settle()
        counts = rows(desktop.stores)
        return {name: counts[name] for name in tables}

    with monkeypatch.context() as earlier:
        earlier.setattr(history.HistoryRepository, "_remove_replaced_readings", lambda *_: None)
        start, kept = work(0), [work(0) for _ in range(30)][-1]
    assert all(kept[name] - start[name] >= 30 for name in tables)

    after = [kept]
    while len(after) < 20 and (len(after) < 3 or after[-1] != after[-2]):
        after.append(work(10))
    left = {name: [counts[name] for counts in after] for name in tables if after[-1][name] > 4}
    assert not left, left
    assert all(before[name] - now[name] <= 20 for before, now in zip(after, after[1:]) for name in tables)


def test_removing_everything_completes_and_stays_complete_while_its_replay_is_cleared(desktop):
    world, account = desktop.world, desktop.account.name
    operations, operation = ManagedDeletionOperations(world.messages), str(uuid4())

    def update():
        world.now += timedelta(hours=1)
        desktop.chat = world.add_chat(desktop.account)
        desktop.projection.catch_up(account)
        status = operations.get(account, operation).status
        with world.messages.read() as db:
            replay = db.execute("SELECT count(*) FROM projection_work WHERE work_kind='reseed' AND conversation_id IS NULL").fetchone()[0]
            updated = db.execute("SELECT updated_at FROM managed_deletion_operations WHERE operation_id=?", (operation,)).fetchone()[0]
        return status, updated, replay

    world.retention.delete_all(account, provenance="creator_delete:" + operation)
    waiting = [update() for _ in range(3)]
    assert [(status, replay) for status, _, replay in waiting] == [(waiting[0][0], 1)] * 3 and waiting[0][0] != "complete"
    revision, wide = operations.target(account)
    assert operations.acknowledge(account, revision, "absent", json.dumps(dict(
        account_ref=account_ref(account), target_revision=revision, store_identity="absent", account_revision=wide)))
    assert operations.get(account, operation).status == "complete"
    later = [update() for _ in range(3)]
    assert later[-1][2] == 0
    assert {status for status, _, _ in later} == {"complete"} and len({updated for _, updated, _ in later}) == 1


def text_analysis(x):
    database, maintained = x.repository.database, maintenance(x)
    retention = CreatorVaultRetention(database, clock=lambda: x.f.clock.now)

    def round_of_work():
        x.f.clock.now += ROUND
        with database.transaction() as db:
            insert_message(db, "chat-0", str(uuid4()), x.f.clock.now)
            advance(db)
        while x.runner.process_batch(ACCOUNT, maximum=8):
            pass
        retention.enforce(ACCOUNT)
        x.f.repositories.projection.catch_up(ACCOUNT)
        assert maintained.run(ACCOUNT).complete
    return dict(canonical=database, analysis=x.f.stores.projections.database, auth=x.auth.database), round_of_work


def test_the_same_text_analysis_again_leaves_no_more_rows(execution):
    assert_no_more_rows(*text_analysis(execution()), "text_analysis")


def test_every_table_is_written_by_this_work_or_named(desktop, execution):
    def note(stores):
        return {name for name, count in rows(stores).items() if count}

    written = set()
    for activity in ACTIVITIES:
        repeat = activity(desktop)
        for step in (repeat, desktop.settle):
            step()
            written |= note(desktop.stores)
        desktop.world.now += ROUND
    stores, round_of_work = text_analysis(execution())
    for _ in range(FEW):
        round_of_work()
        written |= note(stores)
    named = {name for group in (NOT_WRITTEN_HERE, WRITTEN_BY_A_PERSON) for names in group.values() for name in names.split()}
    wrong = sorted((rows(desktop.stores).keys() - written) ^ named)
    assert not wrong, " ".join(wrong)
