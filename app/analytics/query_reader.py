"""Join bounded canonical facts to the selected analysis snapshot."""

from contextlib import contextmanager
from datetime import timedelta
import json

from app.analytics.errors import ProjectionUnavailable
from app.analytics.evidence import EvidenceUnavailable
from app.analytics.message_analysis.read import MessageAnalysisUnavailable
from app.analytics.opaque_refs import account_ref
from app.analytics.query_canonical import CanonicalQuestionScope, reading
from app.analytics.query_contracts import QuestionSnapshot
from app.analytics.query_cursor import digest
from app.analytics.query_execution import QuestionResultInvalid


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


def question_snapshot(state, token, cut, conversation):
    """Bind the question to the pinned rows and their canonical source."""
    count, due, expired_at, mark = state.question_source(conversation)
    return QuestionSnapshot(
        account_ref=state.account_ref, source_revision=state.source_revision,
        source_message_count=count, retention_due_at=due,
        source_snapshot_digest=digest({"mark": mark, "source": token.identity.content_digest, "cut": cut}),
    ), expired_at


class _RowSession(CanonicalQuestionScope):
    def __init__(self, state, account, budget, token, cut, conversation):
        super().__init__(state.messages, account, budget)
        self.state = state
        self.bindings = []
        self.snapshot, self.expired_at = question_snapshot(state, token, cut, conversation)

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
