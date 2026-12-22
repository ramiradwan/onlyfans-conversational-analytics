"""Build a candidate over a witnessed selection without opening unrelated facts."""

from bisect import bisect_left
from fractions import Fraction
from dataclasses import replace
from hashlib import sha256
from heapq import merge

from app.analytics.graph_analysis_facts import (
    AnalysisGraph, CandidateMetrics, binary, expanded_message, header_records,
)
from app.analytics import graph_analysis_versions as versions
from app.analytics.graph_constructors import conversation_timeline
from app.analytics.metrics import update_creator
from app.analytics.opaque_refs import conversation_ref
from app.analytics.projection_encoding import enrichment_digest_components


class Confidence:
    def __init__(self, parent):
        self.samples = tuple(c.copy() for c in parent.confidence)
        self.count = parent.creator.message_count

    def change(self, before, after):
        if before:
            (_, n, _), counts = before
            self.count -= n
            for total, values in zip(self.samples, counts, strict=True):
                total.subtract(values)
        if after:
            self.count += len(after.rows)
            for item, _ in after.rows:
                m = item.enrichment
                self.samples[0][m.sentiment.confidence] += 1
                self.samples[1].update(t.confidence for t in m.topic_entities.topics)
                self.samples[2][m.engagement.confidence] += 1

    def provenance(self, descriptors):
        result = []
        for descriptor, samples in zip(descriptors, self.samples, strict=True):
            count = sum(samples.values())
            total = sum(Fraction(score) * n for score, n in samples.items())
            result.append(descriptor.model_copy(update={
                "analyzed_sample_count": self.count,
                "eligible_sample_count": self.count,
                "sample_coverage": 1.0 if self.count else None,
                "mean_confidence": round(float(total / count), 6) if count else None,
                "unavailable_reason": None if self.count else "no_eligible_samples",
            }))
        return result


def _bridges(parent, changed, replacements, current, graph, plan):
    """Only edges incident on a changed entry and bridges across it can differ."""
    timeline = parent.timeline.copy()
    candidates = set()
    account = parent.creator.account_ref

    def pairs(start, end):
        for i in range(max(1, start), min(len(timeline), end)):
            owner, _, ref = timeline[i]
            if timeline[i - 1][0] == owner:
                yield owner, timeline[i - 1][2], ref

    def record(start, end):
        candidates.update(pairs(start, end))

    for metric in changed:
        key = metric.participant_ref, metric.started_at, metric.conversation_ref
        i = bisect_left(timeline, key)
        record(i, i + 2)
        if timeline.pop(i) != key:
            raise ValueError("analysis_timeline_invalid")
        record(i, i + 1)
    for metric in replacements:
        key = metric.participant_ref, metric.started_at, metric.conversation_ref
        i = bisect_left(timeline, key)
        record(i, i + 1)
        timeline.insert(i, key)
        record(i, i + 2)

    def exists(order, values, owner, left, right):
        item = values.get(right)
        if item is None or item.participant_ref != owner:
            return False
        i = bisect_left(order, (owner, item.started_at, right))
        return i > 0 and order[i - 1][0] == owner and order[i - 1][2] == left

    additions = []
    for key in sorted(candidates):
        owner, left, right = key
        old = exists(parent.timeline, parent.by_ref, *key)
        new = exists(timeline, current, *key)
        if old and new and (parent.by_ref[left].ended_at, parent.by_ref[right].started_at) == (
                current[left].ended_at, current[right].started_at):
            continue
        if old:
            graph.remove((), conversation_timeline(account, owner, (parent.by_ref[left], parent.by_ref[right])))
            plan.closes.append(("relationships", (1, binary(right))))
        if new:
            additions.append(key)
    for owner, left, right in additions:
        graph.add((), conversation_timeline(account, owner, (current[left], current[right])))
        elapsed = versions.ticks(current[left].ended_at, current[right].started_at)
        plan.edges.append(versions.relationship(account, binary(right), 1, right, left, elapsed, 0, owner))


def _records(account, metric, rows, index):
    from app.analytics.graph_analysis_delta import _identity

    left = _identity(account, rows[index - 1][0].enrichment) if index else None
    return expanded_message(account, metric, rows[index][0], left)


def _replace_graph(graph, parent, chat, old, new, check):
    account = parent.creator.account_ref
    before = parent.rows.get(chat, ())
    after = new.rows if new else ()
    if old:
        graph.remove(*header_records(old))
    if new:
        graph.add(*header_records(new.metrics))
    retained = {}
    if old and new and old.participant_ref == new.metrics.participant_ref:
        prior = {item.enrichment.message_ref: i for i, (item, _) in enumerate(before)}
        for j, (item, digest) in enumerate(after):
            check()
            i = prior.get(item.enrichment.message_ref)
            if i is None or before[i][1][-1] != digest or before[i][0].enrichment != item.enrichment:
                continue
            if (not i and not j) or (i and j and
                    (before[i-1][0].enrichment.message_ref, before[i-1][0].enrichment.sent_at) ==
                    (after[j-1][0].enrichment.message_ref, after[j-1][0].enrichment.sent_at)):
                retained[i] = j
    for i in range(len(before)):
        if i not in retained:
            check()
            graph.remove(*_records(account, old, before, i))
    kept = set(retained.values())
    for i in range(len(after)):
        if i not in kept:
            check()
            graph.add(*_records(account, new.metrics, after, i))


def _apply_edit(parent, plan, confidence, graph, old, fact, edit):
    from app.analytics.graph_analysis_order import adjacent, message
    from app.analytics.summary_buckets import edited_minutes, prepare

    chat = binary(old.conversation_ref)
    order = parent.order[chat].update(edit)
    totals = versions._Totals(fact)
    pairs = [{}, {}]
    graph.remove(*header_records(old))
    for sign, rows, indices, ends in ((-1, edit.before, edit.removed, edit.old_ends),
                                     (1, edit.after, edit.inserted, edit.new_ends)):
        confidence.count += sign * len(indices)
        for i in indices:
            m = message(rows, i)
            totals.message(m, sign)
            confidence.samples[0][m.sentiment.confidence] += sign
            for topic in m.topic_entities.topics:
                confidence.samples[1][topic.confidence] += sign
            confidence.samples[2][m.engagement.confidence] += sign
            if sign < 0:
                plan.closes.append(("messages", (binary(m.message_ref),)))
        for i in ends:
            left, right = adjacent(rows, i)
            totals.turn(left, right, sign)
            pairs[sign > 0][right.message_ref] = left, rows[i][0]
    metric = order.metrics(edit.after, old, fact.metrics.unread_count, totals.counts, totals.distributions)
    fact = replace(fact, metrics=metric)
    for i in edit.inserted:
        plan.messages.append((metric, *edit.after[i]))
    before, after = pairs
    for target in sorted(before.keys() | after.keys()):
        left, item = before.get(target, (None, None))
        current, replacement = after.get(target, (None, None))
        if left is not None and current is not None and (
                versions.adjacency(left, item.enrichment) == versions.adjacency(current, replacement.enrichment)):
            continue
        plan.change_pair(old.account_ref, chat, target, left, item, current, replacement)
    for i in edit.old_ends:
        graph.remove(*_records(old.account_ref, old, edit.before, i))
    graph.add(*header_records(metric))
    for i in edit.new_ends:
        graph.add(*_records(old.account_ref, metric, edit.after, i))
    header = (*versions.metadata(fact), str(order.ticks))
    plan.partial = True
    plan.closes.append(("metrics", (chat,)))
    if order.split:
        plan.minute_edits.add(chat)
        summary = edited_minutes(edit)
    else:
        summary = prepare((item.enrichment for item, _ in edit.after), len(edit.after))
    plan.metrics.append((*header, summary))
    plan.payloads[chat] = versions.fact_payload(header, (sha256(order.inputs).digest(),))
    return fact, (old.conversation_ref, len(edit.after), sha256(order.outputs).hexdigest())


def build_from_parent(account, snapshot, previous, plan, scopes, derive, check, local):
    parent = previous.proof
    graph = parent.fork(hashes_only=True)
    changed = set(scopes)
    changed.update(parent.headers[chat][0] for chat in previous.expiring(plan.cutoff))
    confidence = Confidence(parent)
    removed, facts = [], []
    replacements = {}
    for key in sorted(changed):
        check()
        ref = conversation_ref(account, key)
        chat = binary(ref)
        prior = parent.by_ref.get(ref)
        visible = snapshot.question_db.execute("SELECT 1 FROM account_chats WHERE creator_account_id=? "
                                               "AND chat_id=? AND is_deleted=0", (account, key)).fetchone()
        if prior and visible and parent.headers[chat][0] == key:
            update = local(key, prior)
            if update is not None:
                new, replacements[chat] = _apply_edit(parent, plan, confidence, graph, prior, *update)
                removed.append(prior)
                facts.append(new)
                continue
        old = previous(ref) if prior else None
        if old is not None and old.chat != key:
            raise ValueError("analysis_metrics_binding_invalid")
        new = derive(key, old) if visible else None
        if not old and not new:
            continue
        if old:
            removed.append(prior)
        if new:
            facts.append(new)
            replacements[chat], = enrichment_digest_components(
                (item.enrichment for item, _ in new.rows), check=check)
        plan.visit(old, new)
        confidence.change(parent.parts.get(chat), new)
        _replace_graph(graph, parent, chat, prior, new, check)

    added = [f.metrics for f in facts]
    discarded = {m.conversation_ref for m in removed}
    retained = ((ref, m) for ref, m in parent.by_ref.items() if ref not in discarded)
    by_ref = dict(merge(retained, sorted((m.conversation_ref, m) for m in added)))
    _bridges(parent, removed, added, by_ref, graph, plan)
    plan.creator = update_creator(parent, removed, added, by_ref)
    plan.components = []
    metrics, owned = [], set()
    retained = ((parent.headers[binary(m.conversation_ref)][0], m)
                for m in parent.metrics if m.conversation_ref not in discarded)
    # Facts follow the changed chat keys. Account sums above follow reference order.
    for _, metric in merge(retained, ((f.chat, f.metrics) for f in facts), key=lambda pair: pair[0]):
        check()
        chat = binary(metric.conversation_ref)
        metrics.append(metric)
        if chat in replacements:
            owned.add(len(metrics) - 1)
            plan.components.append(replacements[chat])
            plan.fingerprint.update(plan.payloads[chat])
        else:
            plan.components.append(parent.parts[chat][0])
            plan.fingerprint.update(parent.selection[chat])
    summary = AnalysisGraph(parent.creator.account_ref, graph.counts, graph.finish(check))
    return tuple(facts), confidence, CandidateMetrics(metrics, owned), summary, plan
