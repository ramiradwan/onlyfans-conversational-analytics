"""Analyze declared message and context inputs in bounded batches."""

from app.analytics.cancellation import check_cancelled
from app.analytics.analyzers import AnalyzerCachePolicy
from app.analytics.errors import AnalyzerConfigurationInvalid
from app.models.analytics import AnalysisMode, EngagementResult, MessageAnalysisInput, SentimentResult, TopicEntityResult

ANALYZER_BATCH_SIZE = 64
RESULT_TYPES = (SentimentResult, TopicEntityResult, EngagementResult)


def analyzer_policy(analyzer):
    policy = getattr(analyzer, "cache_policy", None)
    if policy is None:
        return None
    if not isinstance(policy, AnalyzerCachePolicy):
        raise AnalyzerConfigurationInvalid()
    if analyzer.mode == AnalysisMode.MODEL and policy.model_digest is None:
        raise AnalyzerConfigurationInvalid()
    if (policy.preceding_messages or policy.following_messages) and not callable(
        getattr(analyzer, "analyze_with_context", None)
    ):
        raise AnalyzerConfigurationInvalid()
    return policy


def analyze_messages(account_id, conversation, ordered, analyzers, descriptors, cancellation, *, reuse=None):
    policies = tuple(analyzer_policy(analyzer) for analyzer in analyzers)
    check_cancelled(cancellation)
    preceding = max((policy.preceding_messages for policy in policies if policy), default=0)
    following = max((policy.following_messages for policy in policies if policy), default=0)

    def input_at(index):
        message = ordered[index]
        return MessageAnalysisInput(
            creator_account_id=account_id, conversation_id=conversation.conversation_id,
            participant_id=conversation.platform_user_id, message_id=message.message_id,
            text=message.text, sent_at=message.sent_at, direction=message.direction,
        )

    for offset in range(0, len(ordered), ANALYZER_BATCH_SIZE):
        check_cancelled(cancellation)
        end = min(offset + ANALYZER_BATCH_SIZE, len(ordered))
        reusable = [reuse(index) for index in range(offset, end)] if reuse else [(None,) * 3] * (end - offset)
        if all(all(outputs) for outputs in reusable):
            yield from zip(ordered[offset:end], reusable, strict=True)
            continue
        messages = {}
        for index in range(max(0, offset - preceding), min(len(ordered), end + following)):
            check_cancelled(cancellation)
            messages[index] = input_at(index)
        for index, previous in enumerate(reusable, offset):
            check_cancelled(cancellation)
            message = messages[index]
            results = []
            for analyzer, descriptor, policy, result_type, reused in zip(
                analyzers, descriptors, policies, RESULT_TYPES, previous, strict=True,
            ):
                check_cancelled(cancellation)
                if reused is not None:
                    results.append(reused)
                    continue
                value = message.model_copy(deep=True)
                if policy and (policy.preceding_messages or policy.following_messages):
                    context = tuple(messages[other].model_copy(deep=True)
                                    for other in range(max(0, index - policy.preceding_messages),
                                                       min(len(ordered), index + policy.following_messages + 1))
                                    if other != index)
                    result = analyzer.analyze_with_context(value, context)
                else:
                    result = analyzer.analyze(value)
                check_cancelled(cancellation)
                results.append(result_type.model_validate({**result.model_dump(),
                    "analyzer_name": descriptor.analyzer_name,
                    "analyzer_revision": descriptor.revision,
                    "analyzer_config_digest": descriptor.config_digest,
                    "analysis_mode": descriptor.mode,
                    "calibration_status": descriptor.calibration_status,
                }))
            yield ordered[index], results
