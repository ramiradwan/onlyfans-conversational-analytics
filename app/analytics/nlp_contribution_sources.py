"""Source validation supplied explicitly to dormant canonical result storage."""
from datetime import datetime, timezone
import hashlib

from app.analytics.canonical_source import read_transaction_evidence
from app.persistence.retention import account_retention
from app.analytics.nlp_findings_store import source_binding
from app.analytics.nlp_record_validation import validate_source_bound_record
from app.analytics.nlp_preview import (
    validate_preview_no_output, validate_preview_output, validate_preview_source,
)
from app.analytics.opaque_refs import account_ref, message_ref, participant_ref
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from app.analytics.source_snapshot import stored_content_digests
from app.nlp.contracts import SourceBinding
from app.nlp.preview_parameters import RECURRENCE_SOURCE_DIGEST


class ContributionSourceGuard:
    binding = staticmethod(source_binding)
    account_ref = staticmethod(account_ref)

    @staticmethod
    def stored_binding(account, location, participant, version):
        return SourceBinding(account_scope=account_ref(account), source_ref=message_ref(account, *location),
                             speaker_ref=participant_ref(account, participant), source_version=version)

    def budget(self, *, wall_clock_ms=30_000):
        if type(wall_clock_ms) is not int or not 1 <= wall_clock_ms <= 30_000:
            raise ValueError('knowledge_validation_budget_invalid')
        return QuestionBudget(QuestionLimits(max_records=100_000, wall_clock_ms=wall_clock_ms))

    def origin_budget(self):
        return QuestionBudget(QuestionLimits(max_records=8, wall_clock_ms=1000))

    def read_source(self, db, spec, location, budget, now):
        conversation_id, message_id = location
        instant = datetime.fromtimestamp(now, timezone.utc)
        source = read_transaction_evidence(
            db, spec.creator_account_id, dict(conversation_id=conversation_id, message_id=message_id),
            budget, exclude_system=True, now=instant,
            incoming_participant=spec.policy_identity_sha256 == RECURRENCE_SOURCE_DIGEST)
        if source is None:
            # Distinguish an expired source from a changed one without loading its words.
            row = db.execute("SELECT sent_at FROM account_messages WHERE creator_account_id=? AND message_id=?",
                             (spec.creator_account_id, message_id)).fetchone()
            cutoff = account_retention(db, spec.creator_account_id).analysis_cutoff(instant)
            if row and cutoff is not None and datetime.fromisoformat(row[0]) <= cutoff:
                raise ValueError('knowledge_source_expired')
        return source

    def source(self, db, spec, member, budget, now):
        source = self.read_source(db, spec, (member.location.conversation_id, member.location.message_id), budget, now)
        if (source is None or source_binding(source) != member.source
                or hashlib.sha256(source.text.encode('utf8')).hexdigest() != member.text_sha256):
            raise ValueError('knowledge_source_changed')
        return source

    def current_input(self, db, spec, budget):
        head = db.execute('SELECT canonical_revision FROM account_heads WHERE creator_account_id=?',
                          (spec.creator_account_id,)).fetchone()
        if head is None or head[0] != spec.input.canonical_revision:
            raise ValueError('knowledge_input_changed')
        digests = stored_content_digests(db, spec.creator_account_id, head[0],
                                         check=budget.check, consume=budget.consume)
        if "sha256:" + spec.input.canonical_content_sha256 not in digests:
            raise ValueError('knowledge_input_changed')

    @staticmethod
    def record(profile, source, frame, *, resolved=None):
        return validate_source_bound_record(profile, source, frame, resolved=resolved)

    @staticmethod
    def preview_output(spec, profile, sources, frame):
        return validate_preview_output(spec, profile, sources, frame)

    @staticmethod
    def preview_source(output, profile, member, source):
        return validate_preview_source(output, profile, member, source)

    @staticmethod
    def preview_no_output(spec, profile, sources, outcome):
        return validate_preview_no_output(spec, profile, sources, outcome)
