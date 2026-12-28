"""Check the input bounds for exports and independent message analysis."""

import pytest
from pydantic import ValidationError

from app.analytics.enrichment import EnrichmentStage
from app.analytics.analyzers import AnalyzerCachePolicy, RuleBasedSentimentAnalyzer
from app.analytics.errors import AnalyzerConfigurationInvalid
from app.analytics.message_analysis.rows import MessageAnalyzer
from app.models.analytics import AnalysisMode
from tests.test_enrichment_input_batches import contextual_stage, conversation

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.mark.parametrize("fields", [
    {"preceding_messages": -1}, {"preceding_messages": 33}, {"following_messages": True},
    {"model_digest": "unversioned"}, {"context_revision": ""}, {"unknown": "value"},
])
def test_input_policy_is_closed_and_bounded(fields):
    with pytest.raises(ValidationError):
        AnalyzerCachePolicy(**{"taxonomy_revision": "test.v1", **fields})


def test_context_requires_an_explicit_analyzer_interface():
    analyzer = RuleBasedSentimentAnalyzer()
    analyzer.cache_policy = AnalyzerCachePolicy(taxonomy_revision="test.v1", preceding_messages=1)
    with pytest.raises(AnalyzerConfigurationInvalid):
        EnrichmentStage(sentiment=analyzer)


def test_runtime_input_policy_drift_is_rejected():
    stage = EnrichmentStage()
    stage.sentiment.cache_policy = AnalyzerCachePolicy(taxonomy_revision="changed.v2")
    with pytest.raises(AnalyzerConfigurationInvalid):
        stage.enrich_conversation("account", conversation(1))


def test_model_reuse_requires_a_model_artifact():
    analyzer = RuleBasedSentimentAnalyzer()
    analyzer.mode = AnalysisMode.MODEL
    with pytest.raises(AnalyzerConfigurationInvalid):
        EnrichmentStage(sentiment=analyzer)


@pytest.mark.parametrize("before,after", [(1, 0), (0, 1)])
def test_a_context_dependent_stage_cannot_analyze_independent_messages(before, after):
    with pytest.raises(ValueError, match="message_analysis_needs_independent_messages"):
        MessageAnalyzer(contextual_stage(before, after))
