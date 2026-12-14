"""In-memory category counts over sealed records for comparison with the SQL reader."""
from collections import Counter, defaultdict

from app.analytics.query_contracts import SourceSpan
from app.models.analytics import AnalyticsWindow, WindowScope


class NavigationAccumulator:
    def __init__(self, descriptor):
        self.descriptor = descriptor
        self._membership = {}
        self._support = []
        for index, group in enumerate(descriptor.groups):
            self._support.append(dict(messages=set(), conversations=set(), complete=set(), partial=set()))
            for member in group.member_ids:
                self._membership.setdefault((group.task, member), []).append(index)

    def observe(self, task, category, reference, state, seen_groups, check):
        for index in self._membership.get((task, category), ()):
            check()
            if index in seen_groups:
                continue
            seen_groups.add(index)
            row = self._support[index]
            row['messages'].add(reference.message_ref)
            row['conversations'].add(reference.conversation_ref)
            row[state].add(reference.message_ref)

    def rows(self, tasks):
        complete = {task['task']: task['complete_messages'] for task in tasks}
        return [dict(group_id=group.group_id, task=group.task,
                     supporting_messages=len(row['messages']),
                     supporting_conversations=len(row['conversations']),
                     complete_supporting_messages=len(row['complete']),
                     partial_supporting_messages=len(row['partial']),
                     share_of_complete_messages=(len(row['complete']) / complete[group.task]
                                                 if complete[group.task] else None))
                for group, row in zip(self.descriptor.groups, self._support)]


def _summarize(
    profile, inventory, labels, selected, records, budget, *, with_evidence=True, navigation=None
):
    tasks, evidence = [], []
    for binding in profile.bindings:
        component = profile.component(binding.component_id)
        descriptor = next(t for t in component.tasks if t.task == binding.task)
        counts = Counter()
        totals = defaultdict(
            lambda: {
                "messages": set(),
                "conversations": set(),
                "complete": set(),
                "partial": set(),
                "occurrences": set(),
            }
        )
        for item, ref, location in selected:
            budget.check()
            record = records.get(item["record_digest"])
            payload = (
                next(
                    t.result.payload
                    for t in record.tasks
                    if t.result.payload.task == binding.task
                )
                if record
                else None
            )
            state = item["status"] if payload is None else payload.outcome
            state = (
                "complete"
                if state.startswith("assessed_")
                else "pending" if state == "unprocessed" else state
            )
            counts[state] += 1
            if payload is None or state not in ("complete", "partial"):
                continue
            seen_groups = set() if navigation is not None else None
            for finding in payload.findings:
                budget.check()
                category = (
                    finding.topic_id
                    if binding.task == "message_topics"
                    else finding.concept_id
                )
                if navigation is not None:
                    navigation.observe(binding.task, category, ref, state, seen_groups, budget.check)
                row = totals[category]
                span = (
                    None
                    if binding.task == "message_topics"
                    else SourceSpan(start=finding.span.start, end=finding.span.end)
                )
                occurrence = (
                    ref.message_ref,
                    ref.source_version_digest,
                    category,
                    None if span is None else (span.start, span.end),
                )
                if occurrence in row["occurrences"]:
                    continue
                row["occurrences"].add(occurrence)
                row["messages"].add(ref.message_ref)
                row["conversations"].add(ref.conversation_ref)
                row[state].add(ref.message_ref)
                if with_evidence:
                    evidence.append(
                        (
                            binding.task,
                            category,
                            ref.message_ref,
                            -1 if span is None else span.start,
                            -1 if span is None else span.end,
                            state,
                            ref.model_copy(update={"span": span}),
                            location,
                        )
                    )
        rows = []
        for category in descriptor.enabled_ids:
            row, label = totals[category], labels[(descriptor.task_contract, category)]
            rows.append(
                {
                    **{
                        k: label[k]
                        for k in (
                            "category_id",
                            "display_label",
                            "label_status",
                            "label_identity_sha256",
                        )
                    },
                    "supporting_messages": len(row["messages"]),
                    "supporting_conversations": len(row["conversations"]),
                    "occurrences": len(row["occurrences"]),
                    "complete_supporting_messages": len(row["complete"]),
                    "partial_supporting_messages": len(row["partial"]),
                    "share_of_complete_messages": (
                        len(row["complete"]) / counts["complete"]
                        if counts["complete"]
                        else None
                    ),
                }
            )
        tasks.append(
            {
                "task": binding.task,
                "task_contract": descriptor.task_contract,
                "component_id": component.component_id,
                "component_sha256": "sha256:" + component.identity_digest(),
                "taxonomy": descriptor.taxonomy,
                "availability": (
                    "pending"
                    if counts["pending"] or not inventory["scan_complete"]
                    else "partial" if len(selected) != counts["complete"] else "current"
                ),
                "eligible_messages": len(selected),
                "complete_messages": counts["complete"],
                "partial_messages": counts["partial"],
                "pending_messages": counts["pending"],
                "failed_messages": counts["failed"],
                "unsupported_messages": counts["unsupported"],
                "uncertain_messages": counts["uncertain"],
                "scan_complete": inventory["scan_complete"],
                "rows": rows,
            }
        )
    return tasks, evidence


def _effective(selected):
    times = [ref.sent_at for _, ref, _ in selected]
    return AnalyticsWindow(
        scope=WindowScope.EFFECTIVE,
        start=min(times) if times else None,
        end=max(times) if times else None,
    )


def _select(sources, start, end, direction, *, end_exclusive=False, conversation=None):
    return [
        (item, ref, location)
        for item, ref, location in sources
        if (start is None or start <= ref.sent_at)
        and (
            end is None or (ref.sent_at < end if end_exclusive else ref.sent_at <= end)
        )
        and direction in ("all", item["direction"])
        and conversation in (None, ref.conversation_ref)
    ]
