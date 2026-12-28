import { webcrypto } from 'node:crypto';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import comparison from '../../shared/analytics/findings-comparison.v5.json';
import evidence from '../../shared/analytics/findings-evidence.v5.json';
import published from '../../shared/analytics/findings-response.v5.json';
import subsetComparison from '../../shared/analytics/findings-comparison-mentions.v5.json';
import subsetEvidence from '../../shared/analytics/findings-evidence-mentions.v5.json';
import subsetPublished from '../../shared/analytics/findings-response-mentions.v5.json';
import jointComparison from '../../shared/analytics/findings-comparison-joint.v5.json';
import jointEvidence from '../../shared/analytics/findings-evidence-joint.v5.json';
import jointPublished from '../../shared/analytics/findings-response-joint.v5.json';
import { publication } from '../src/analytics/findingsPublication';
import { parseFindings, type FindingsRequest } from '../src/analytics/findingsContract';
import { expectedAccountRef, parseEvidenceContext } from '../src/analytics/questionContract';

beforeEach(() => vi.stubGlobal('crypto', webcrypto));
afterEach(() => vi.unstubAllGlobals());

function requestFor(value: typeof published | typeof comparison): FindingsRequest {
  return { baseline: { ...publication.parse(value.publication),
    requested_window: { scope: 'requested', start: value.requested_window.start, end: value.requested_window.end } },
  direction: 'all', conversation_ref: null, evidence_offset: 0, evidence_limit: 50, conversation_offset: 0, conversation_limit: 50 };
}
describe('published findings response fixtures', () => {
  it.each([
    ['mentions', subsetPublished, subsetComparison, subsetEvidence, ['concept_mentions']],
    ['joint', jointPublished, jointComparison, jointEvidence, ['message_topics', 'concept_mentions']],
  ] as const)('accepts the published %s task set and exact live Unicode evidence', async (_name, current, previous, source, tasks) => {
    const result = parseFindings(current, requestFor(current));
    expect(result.schema_version).toBe('analytics-findings.v5');
    expect(result.publication.account_ref).toBe(await expectedAccountRef(source.account_id));
    expect(result.tasks.map((task) => task.task)).toEqual(tasks);
    for (const task of result.tasks) {
      expect(task.eligible_messages).toBe(2); expect(task.complete_messages).toBe(2);
      expect(task.rows[0].supporting_messages).toBe(task.task === 'concept_mentions' ? 2 : 0);
      expect(task.rows[0].occurrences).toBe(task.task === 'concept_mentions' ? 4 : 0);
    }
    const comparisonResult = parseFindings(previous, requestFor(previous));
    expect(comparisonResult.comparison.availability).toBe('available');
    expect(comparisonResult.comparison.tasks.map((task) => task.task)).toEqual(tasks);
    const reference = result.evidence_page.items.find((item) => item.task === 'concept_mentions'
      && item.reference.message_ref === source.resolved_evidence.reference.message_ref && item.reference.span?.start === 7)!.reference;
    const card = parseEvidenceContext(source.resolved_evidence, reference);
    const resolved = card.items[card.anchor_index];
    expect(resolved.reference.span).toEqual({ start: 7, end: 11 });
    expect(resolved.browser_span).toEqual({ start: 8, end: 12 });
    expect(resolved.text.slice(resolved.browser_span!.start, resolved.browser_span!.end)).toBe('echo');
  });
  it('accepts actual published-generation counts labels and independent prior coverage', async () => {
    const result = parseFindings(published, requestFor(published));
    expect(result.publication.account_ref).toBe(await expectedAccountRef(evidence.account_id));
    for (const task of result.tasks) {
      expect(task.eligible_messages).toBe(8); expect(task.complete_messages).toBe(3);
      expect([task.partial_messages, task.pending_messages, task.failed_messages, task.unsupported_messages, task.uncertain_messages]).toEqual([1, 1, 1, 1, 1]);
    }
    const rows = result.tasks.flatMap((task) => task.rows);
    expect(rows.length).toBeGreaterThan(0);
    for (const row of rows) expect(row).toMatchObject({ label_status: 'id_only', display_label: row.category_id });
    const bounded = parseFindings(comparison, requestFor(comparison));
    expect(bounded.comparison.availability).toBe('available');
    expect(bounded.comparison.requested_window?.end).toBe(bounded.requested_window.start);
    expect(bounded.comparison.tasks[0].complete_messages).not.toBe(bounded.tasks[0].complete_messages);
  });
  it('accepts the actual live-resolver response for the second Unicode occurrence', () => {
    const result = parseFindings(published, requestFor(published));
    const reference = result.evidence_page.items.find((item) => item.task === 'concept_mentions'
      && item.reference.message_ref === evidence.resolved_evidence.reference.message_ref && item.reference.span?.start === 7)!.reference;
    const card = parseEvidenceContext(evidence.resolved_evidence, reference);
    const source = card.items[card.anchor_index];
    expect(source.reference.span).toEqual({ start: 7, end: 11 });
    expect(source.browser_span).toEqual({ start: 8, end: 12 });
    expect(source.text.slice(source.browser_span!.start, source.browser_span!.end)).toBe('echo');
  });
});
