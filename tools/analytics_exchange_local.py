"""Synthetic graph exchange with an independent SQLite round trip."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
import sqlite3
from uuid import uuid4

from app.analytics.exchange_codec import (
    ExchangeInvalid, decode_exchange, encode_exchange, facts_digest,
    question_definitions, seal_exchange, source_binding, validate_exchange,
)
from app.analytics.exchange_contracts import ExchangeSnapshot, PublishedExchange
from app.analytics.graph_export import export_account
from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS, historical_retention_cutoff
from app.analytics.opaque_refs import account_ref
from app.persistence.retention import ArchivePolicy
from app.analytics.query_canonical import Reading
from app.analytics.query_contracts import QuestionSnapshot
from app.analytics.query_facts import QuestionConversation, QuestionMessage
from app.analytics.query_handlers import no_later_creator_reply, pricing_discussions
from app.analytics.query_service import AnalyticsQuestionService, RegisteredQuestion
from app.security.runtime_policy import AuthContext, AuthorizationEpoch, RuntimePolicy


def bundle_from_artifact(source, artifact):
    facts = source.facts()
    projection = artifact.projection
    snapshot = ExchangeSnapshot(account_ref=projection.account_ref, source_revision=projection.source_revision,
        projection_generation=projection.projection_generation, generation_id="exchange-" + projection.projection_digest[7:],
        canonical_content_digest=projection.canonical_content_digest, projection_digest=projection.projection_digest,
        derived_at=source.now, source_message_count=len(facts.observations),
        retention_due_at=min((m.evidence.sent_at + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS) for m in facts.observations), default=None))
    artifact = artifact.model_copy(update={"nodes": sorted(artifact.nodes, key=lambda n: n.node_id),
                                           "edges": sorted(artifact.edges, key=lambda e: e.edge_id)})
    return seal_exchange(artifact=artifact, snapshot=snapshot, facts=facts,
                         source_facts_digest=facts_digest(facts), question_definitions=question_definitions())


class SQLiteExchangeTarget:
    """Keep a single complete exchange in a local conformance database."""

    def __init__(self, directory: Path, source):
        directory.mkdir(parents=True, exist_ok=True)
        self.source = source
        self.repositories = source.attach_canonical(directory)
        self.path = directory / "exchange.sqlite3"
        self.database = sqlite3.connect(self.path)
        self.database.execute("""CREATE TABLE IF NOT EXISTS exchanges (
            slot INTEGER PRIMARY KEY CHECK(slot=1), digest TEXT NOT NULL,
            generation TEXT NOT NULL, document BLOB NOT NULL)""")
        self.prepared = None

    def build(self):
        artifact = export_account(self.source.account, self.source.account_read_model(self.source.account),
                                  cutoff=historical_retention_cutoff(self.source.now))
        return self.import_bytes(encode_exchange(bundle_from_artifact(self.source, artifact)))

    @staticmethod
    def receipt(bundle, generation):
        return PublishedExchange(account_ref=bundle.snapshot.account_ref, generation_id=generation,
            content_digest=bundle.content_digest, source=source_binding(bundle),
            retention_due_at=bundle.snapshot.retention_due_at)

    def import_bytes(self, raw, *, fault=lambda _: None):
        bundle = decode_exchange(raw, expected=self.source.binding(), now=self.source.now)
        document = encode_exchange(bundle)
        with self.database:
            self.database.execute("BEGIN IMMEDIATE")
            existing = self.database.execute("SELECT digest,generation,document FROM exchanges").fetchone()
            if existing and existing[0] == bundle.content_digest:
                if existing[2] != document:
                    raise ExchangeInvalid("analytics_exchange_identity_conflict")
                generation = existing[1]
            else:
                generation = uuid4().hex
                self.database.execute("INSERT OR REPLACE INTO exchanges VALUES (1,?,?,?)",
                                      (bundle.content_digest, generation, document))
                fault("stored")
                validate_exchange(bundle, expected=self.source.binding(), now=self.source.now)
        receipt = self.receipt(bundle, generation)
        self.export(receipt)
        return receipt

    def export(self, receipt):
        token = self.database_token()
        row = self.database.execute("SELECT document FROM exchanges WHERE digest=? AND generation=?",
                                    (receipt.content_digest, receipt.generation_id)).fetchone()
        if row is None:
            raise ExchangeInvalid("analytics_exchange_not_published")
        bundle = decode_exchange(row[0], expected=self.source.binding(), now=self.source.now)
        if receipt != self.receipt(bundle, receipt.generation_id) or self.database_token() != token:
            raise ExchangeInvalid("analytics_exchange_source_changed")
        self.prepared = (bundle, token)
        return encode_exchange(bundle)

    def database_token(self):
        stat = self.path.stat()
        return (self.database.total_changes, self.database.execute("PRAGMA data_version").fetchone()[0],
                self.database.execute("PRAGMA schema_version").fetchone()[0], stat.st_dev, stat.st_ino)

    @contextmanager
    def open(self, account, budget):
        budget.check()
        if account != account_ref(self.source.account):
            raise ExchangeInvalid("analytics_exchange_account")
        if self.prepared is None:
            raise ExchangeInvalid("analytics_exchange_not_prepared")
        bundle, token = self.prepared

        def current():
            budget.check()
            if self.source.binding() != source_binding(bundle) or self.database_token() != token:
                raise ExchangeInvalid("analytics_exchange_source_changed")
            if bundle.snapshot.retention_due_at is not None and bundle.snapshot.retention_due_at <= self.source.now:
                raise ExchangeInvalid("analytics_exchange_expired")
            budget.check()

        current()
        session = ExchangeFactsSession(bundle, current)
        yield session
        session.assert_current(session.snapshot, budget)

    def close(self):
        self.database.close()


class ExchangeFactsSession:
    # Exchange facts describe retained conversations without an inventory proof.
    reading = Reading()

    def __init__(self, bundle, current):
        self.bundle, self.current = bundle, current
        snapshot = bundle.snapshot
        self.retention = ArchivePolicy(snapshot.account_ref, False, "disabled", None, 0, False)
        self.expired_at = historical_retention_cutoff(snapshot.derived_at)
        self.snapshot = QuestionSnapshot(account_ref=snapshot.account_ref, source_revision=snapshot.source_revision,
            source_message_count=snapshot.source_message_count, retention_due_at=snapshot.retention_due_at,
            source_snapshot_digest=bundle.content_digest)
        self.references = {m.message_ref: m.evidence for m in bundle.facts.observations}

    def assert_current(self, snapshot, budget):
        budget.check()
        self.current()
        if snapshot != self.snapshot:
            raise ExchangeInvalid("analytics_exchange_source_changed")

    def conversations(self, question, budget):
        grouped = {c.conversation_ref: [] for c in self.bundle.facts.conversations}
        for item in self.bundle.facts.observations:
            budget.consume()
            classification = item.classification
            grouped[item.evidence.conversation_ref].append(QuestionMessage(item.message_ref,
                item.evidence.sent_at, item.role, item.kind, item.order, item.ordering,
                classification.status, classification.input_version_digest == item.evidence.source_version_digest,
                classification.language))
        for item in self.bundle.facts.conversations:
            yield QuestionConversation(item.conversation_ref, tuple(grouped[item.conversation_ref]), item.coverage)

    def evidence(self, message, budget):
        budget.consume()
        return self.references[message.message_ref], None


def execute_question(reader, source, plan=None, *, limits=None):
    policy = RuntimePolicy(AuthContext("synthetic-principal", source.account, "creator"), AuthorizationEpoch(0))
    options = {} if limits is None else {"limits": limits}
    service = AnalyticsQuestionService(reader, (
        RegisteredQuestion("no_later_creator_reply.v1", "exchange.v1", no_later_creator_reply),
        RegisteredQuestion("pricing_discussions.v1", "exchange.v1", pricing_discussions)),
        clock=lambda: source.now, **options)
    return service.execute(policy, plan or source.plan())
