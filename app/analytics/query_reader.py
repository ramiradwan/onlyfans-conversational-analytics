"""Join bounded canonical facts to the selected analysis snapshot."""

from contextlib import contextmanager, nullcontext, ExitStack
from dataclasses import replace
from datetime import timedelta
import json

from app.analytics.errors import ProjectionUnavailable
from app.analytics.evidence import EvidenceUnavailable
from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.historical_derivation import published_cutoff, same_pipeline
from app.analytics.message_analysis.read import MessageAnalysisUnavailable
from app.analytics.opaque_refs import account_ref
from app.analytics.query_canonical import CanonicalQuestionScope
from app.analytics.query_contracts import QuestionEvidence, RowQuestionSnapshot
from app.analytics.query_cursor import digest
from app.analytics.query_execution import QuestionResultInvalid
from app.analytics.query_publication import reading
from app.analytics.query_sql import bounded_sql


class RowQuestionReader:
    def __init__(self, source, rows, account, policy, evidence, conversation):
        self.source, self.rows, self.account = source, rows, account
        self.policy, self.evidence, self.conversation = policy, evidence, conversation

    @contextmanager
    def open(self, partition, budget):
        if partition != account_ref(self.account):
            raise QuestionResultInvalid()
        budget.check()
        epoch = self.evidence.binding_epoch()

        def verify(connection):
            # Confirmation can move independently of the message revision.
            budget.consume(3)
            return (self.source.observed_token_in(connection, self.account) == token
                    and reading(connection, self.account) == session.reading)

        try:
            with self.rows.snapshot(self.account, verify=verify, budget=budget) as (state, cut):
                budget.consume(2)
                token = self.source.observed_token_in(state.messages, self.account)
                if token is None or token.revision != state.source_revision:
                    raise ProjectionUnavailable(availability="building")
                session = _RowSession(state, self.account, budget, token, cut, self.conversation)
                yield session
        except MessageAnalysisUnavailable as error:
            raise error.as_read_error() from error
        budget.check()
        if session.bindings:
            self.evidence.bind_report(self.policy, session.bindings, self.evidence._clock(),
                                     budget, epoch, source_cut=cut)


class _RowSession(CanonicalQuestionScope):
    def __init__(self, state, account, budget, token, cut, conversation):
        super().__init__(state.messages, account, budget)
        self.state = state
        self.bindings = []
        count, due, self.projection_cutoff, mark = state.question_source(conversation)
        self.snapshot = RowQuestionSnapshot(
            account_ref=state.account_ref, source_revision=state.source_revision,
            source_message_count=count, retention_due_at=due,
            source_snapshot_digest=digest({"mark": mark, "source": token.identity.content_digest, "cut": cut}),
        )

    def _places(self, question, budget, *, activity):
        tick = timedelta(microseconds=1)
        start = max(question.plan.start, question.retention_cutoff_exclusive + tick)
        end = question.plan.end
        return self.state.question_places(start, end if activity else end - tick,
                                          question.plan.filters.conversation_ref, budget, activity=activity)

    def reply_candidates(self, question, budget):
        from app.analytics.query_reply_source import reply_witnesses
        return reply_witnesses(self, question, self._places(question, budget, activity=False))

    def activity_chats(self, question, budget):
        places = self._places(question, budget, activity=True)
        rows = self.connection.execute("""SELECT chat_id FROM account_messages
            WHERE +creator_account_id=? AND rowid IN (SELECT value FROM json_each(?))""",
            (self.account, json.dumps(places))).fetchall()
        if len(rows) != len(places):
            raise MessageAnalysisUnavailable("behind")
        return (row[0] for row in rows)

    def evidence(self, message, budget):
        from app.analytics.canonical_source import read_transaction_evidence

        location = self.locations[message.message_ref]
        record = read_transaction_evidence(self.connection, self.account, location, budget, exclude_system=True)
        if record is None or self.snapshot.retention_due_at is None:
            raise EvidenceUnavailable()
        reference = record.reference()
        if (reference.source_revision != self.snapshot.source_revision
                or reference.message_ref != message.message_ref or reference.sent_at != message.sent_at):
            raise EvidenceUnavailable()
        self.bindings.append((reference, location, self.snapshot.retention_due_at))
        return reference, location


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
