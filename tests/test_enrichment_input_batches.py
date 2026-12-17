"""Bound the working set of analysis inputs and isolate analyzer mutations."""

from datetime import datetime, timedelta, timezone
import weakref

import pytest

from app.analytics import enrichment_inputs as inputs
from app.analytics.analyzers import (
    AnalyzerCachePolicy, RuleBasedSentimentAnalyzer, RuleBasedTopicEntityAnalyzer, RuleBasedEngagementAnalyzer,
)
from app.analytics.enrichment import EnrichmentStage
from app.analytics.errors import ProjectionBuildCancelled
from app.models.analytics import CanonicalConversation, CanonicalMessage

pytestmark = pytest.mark.ci_tier('integration')

NOW = datetime(2026, 9, 18, 12, tzinfo=timezone.utc)
BASES = (RuleBasedSentimentAnalyzer, RuleBasedTopicEntityAnalyzer, RuleBasedEngagementAnalyzer)


def conversation(count):
    return CanonicalConversation(conversation_id='chat', platform_user_id='fan', messages=[
        CanonicalMessage(message_id=str(index), source_ordinal=index, text='Thanks café $10',
                         sent_at=NOW + timedelta(minutes=index), direction='inbound')
        for index in range(count)
    ])


def contextual_stage(before=32, after=32, *, mutate=False):
    analyzers = []
    for base in BASES:
        class Contextual(base):
            cache_policy = AnalyzerCachePolicy(taxonomy_revision='synthetic.v1',
                preceding_messages=before, following_messages=after)
            def analyze_with_context(self, message, context):
                result = self.analyze(message)
                if mutate:
                    object.__setattr__(message, 'text', 'changed')
                    for other in context:
                        object.__setattr__(other, 'text', 'changed')
                return result
        analyzers.append(Contextual())
    return EnrichmentStage(sentiment=analyzers[0], topics_entities=analyzers[1], engagement=analyzers[2])


def test_context_inputs_stay_bounded_and_release_each_batch(monkeypatch):
    references = []
    observed = []
    model = inputs.MessageAnalysisInput

    def construct(**kwargs):
        value = model(**kwargs)
        references.append(weakref.ref(value))
        observed.append(sum(reference() is not None for reference in references))
        return value

    monkeypatch.setattr(inputs, 'MessageAnalysisInput', construct)
    output = contextual_stage().enrich_conversation('synthetic-owner', conversation(193))
    assert max(observed) <= 129
    assert len(references) == 96 + 128 + 97 + 33
    assert all(reference() is None for reference in references)
    assert len(output) == 193


def test_analyzer_mutation_cannot_change_other_inputs():
    source = conversation(65)
    assert contextual_stage(2, 2).enrich_conversation('synthetic-owner', source) == (
        contextual_stage(2, 2, mutate=True).enrich_conversation('synthetic-owner', source)
    )


@pytest.mark.parametrize('cancel_after', [0, 10, 65])
def test_input_preparation_obeys_cancellation(monkeypatch, cancel_after):
    model = inputs.MessageAnalysisInput
    created = []

    def construct(**kwargs):
        created.append(kwargs['message_id'])
        return model(**kwargs)

    monkeypatch.setattr(inputs, 'MessageAnalysisInput', construct)
    with pytest.raises(ProjectionBuildCancelled):
        contextual_stage().enrich_conversation('synthetic-owner', conversation(193),
                                              cancellation_check=lambda: len(created) >= cancel_after)
    assert len(created) == cancel_after
