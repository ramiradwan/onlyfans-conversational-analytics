"""Join bounded canonical facts to an exact published analytics generation."""

from contextlib import contextmanager, nullcontext, ExitStack
from dataclasses import replace

from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.query_contracts import QuestionEvidence

from app.analytics.errors import ProjectionUnavailable
from app.analytics.evidence import EvidenceUnavailable
from app.analytics.historical_derivation import published_cutoff, same_pipeline
from app.analytics.opaque_refs import account_ref
from app.analytics.query_execution import QuestionResultInvalid


class PublishedQuestionReader:
    def __init__(self, source, store, account, policy, evidence, pipeline_revision, config_digest, *, preparing=None, connections=None, conversation=None):
        self.source, self.store, self.account = source, store, account
        self.policy, self.evidence_resolver = policy, evidence
        self.pipeline_revision, self.config_digest = pipeline_revision, config_digest
        self.preparing = preparing
        self.connections = connections
        self.conversation = conversation

    def publication(self, scope, budget, read=None):
        read = read or getattr(self.store, "question_snapshot", None)
        if read is None:
            raise ProjectionUnavailable(reason_code="analytics_question_store_unavailable")
        snapshot, revision, config = read(self.account, scope if getattr(scope, 'published', False) else scope.identity, budget)
        if not same_pipeline(revision, self.pipeline_revision) or config != self.config_digest:
            raise ProjectionUnavailable(reason_code="analytics_question_pipeline_changed")
        return snapshot, published_cutoff(revision)

    @contextmanager
    def open(self, partition, budget):
        if partition != account_ref(self.account):
            raise QuestionResultInvalid()
        budget.check()
        acquire = getattr(self.store, "question_publications", None)
        epoch = self.evidence_resolver.binding_epoch() if self.store is not None else None
        with ExitStack() as owned:
            analytics_lease = None
            if self.connections is not None:
                canonical_lease, analytics_lease = owned.enter_context(
                    self.connections.borrow(self.source, self.store, self.account, budget))
                owned.enter_context(self.source.use_question_connection(canonical_lease))
            if hasattr(self.source, "published_questions"):
                owned.enter_context(self.source.published_questions())
            scope = owned.enter_context(self.source.open_question_scope(self.account, budget))
            scope.conversation = self.conversation
            if analytics_lease is not None:
                owned.enter_context(self.store.activation.read_scope(connection=scope.connection))
            with (acquire(self.account, budget, lease=analytics_lease) if analytics_lease is not None
                  else acquire(self.account, budget) if acquire is not None else nullcontext(None)) as read:
                try:
                    session = _QuestionSession(self, scope, self.publication(scope, budget, read), read)
                    yield session
                finally:
                    if getattr(scope, "pin", None) is not None:
                        scope.pin.close()
                session.assert_current(session.snapshot, budget)
        budget.check()
        if session.bindings:
            self.evidence_resolver.bind_report(self.policy, session.bindings,
                self.evidence_resolver._clock(), budget, epoch, source_cut=scope.cut,
                snapshot=session.snapshot)


class _QuestionSession:
    def __init__(self, owner, scope, publication, publication_read=None):
        self.owner, self.scope = owner, scope
        self.snapshot, self.projection_cutoff = publication
        self.publication_read = publication_read
        self.bindings = []

    def assert_current(self, snapshot, budget):
        close_cursors = getattr(self.scope.connection, 'close_cursors', None)
        if callable(close_cursors):
            close_cursors()
        self.scope.check(budget)
        changed = False
        for ref, location, _ in self.bindings:
            message = self.owner.source.read_evidence_message(self.owner.account, location, budget)
            if message is None or message.reference().source_version_digest != ref.source_version_digest:
                changed = True
                break
        if self.owner.publication(self.scope, budget, self.publication_read) != (snapshot, self.projection_cutoff):
            raise ProjectionUnavailable(availability="building")
        if changed:
            raise EvidenceUnavailable()
        self.scope.check(budget)

    @property
    def reading(self):
        return self.scope.reading

    def reply_slice(self, question, after, budget):
        from app.analytics.publication_results import reply_page
        from app.analytics.query_sql import bounded_sql

        db = getattr(self.scope, "analytics", None)
        if db is None or 'conversations' in vars(self.scope):
            return None
        with bounded_sql(db, budget):
            page = reply_page(db, question, after, budget, self.reading)
        if page is not None:
            self.scope.reply_refs = page[0]
        return page

    def conversations(self, question, budget):
        for conversation in self.scope.conversations(question, budget):
            if question.plan.question == "pricing_discussions.v1":
                classifications = self.owner.store.question_pricing(self.owner.account,
                    self.snapshot, [m.message_ref for m in conversation.messages], budget)
                conversation = replace(conversation, messages=tuple(replace(message,
                    pricing=classifications.get(message.message_ref, "missing"),
                    classification_current=message.message_ref in classifications)
                    for message in conversation.messages))
            yield conversation

    def evidence(self, message, budget):
        location = self.scope.locations[message.message_ref]
        if isinstance(location, tuple):
            conversation, rowid, version = location
            budget.consume()
            row = self.scope.connection.execute(
                "SELECT chat_id,message_id FROM account_messages WHERE rowid=? AND creator_account_id=?",
                (rowid, self.owner.account)).fetchone()
            if row is None or not version:
                raise EvidenceUnavailable()
            location = EvidenceLocation(conversation_id=row[0], message_id=row[1])
            reference = QuestionEvidence(account_ref=self.snapshot.account_ref, conversation_ref=conversation,
                message_ref=message.message_ref, source_revision=self.snapshot.source_revision,
                sent_at=message.sent_at, source_version_digest=version)
            record = self.owner.source.read_evidence_message(self.owner.account, location, budget)
            if record is None:
                raise EvidenceUnavailable()
            if record.reference().source_version_digest == version:
                self.bindings.append((reference, location, self.snapshot.retention_due_at))
            return reference, location
        record = self.owner.source.read_evidence_message(self.owner.account, location, budget)
        if record is None:
            raise EvidenceUnavailable()
        reference = record.reference()
        if (reference.source_revision != self.snapshot.source_revision
                or reference.message_ref != message.message_ref
                or reference.sent_at != message.sent_at):
            raise EvidenceUnavailable()
        if self.snapshot.retention_due_at is None:
            raise EvidenceUnavailable()
        budget.consume()
        self.owner.evidence_resolver.bind(self.owner.policy, reference, location,
            valid_until=self.snapshot.retention_due_at,
            cancellation_check=lambda: budget.check() or False)
        return reference, location
