/** STORY ONLY: invented response and source text for isolated visual inspection. */
import type { AccountRef } from '../analytics/analyticsContract';
import { navigationCanonicalJson, type FindingsRequest, type FindingsResponse, type FindingsTask, type NavigationDeclaration } from '../analytics/findingsContract';
import type { FindingsScope } from '../analytics/findingsPublication';
import type { QuestionEvidence, SourceEvidence } from '../analytics/questionContract';

export const findingsAccount = 'synthetic-question-account';
const digest = `sha256:${'1'.repeat(64)}`;
export const identity = { account_ref: 'a1:f4b9e6888355be647493a70419d2b6320d6d58375f062450acb63246a8ff202f' as AccountRef,
  source_revision: 7, schema_version: 'analytics-findings-publication.v1' as const,
  publication_id: '0123456789ab4def8123456789abcdef', publication_revision: 2,
  cut_at: '2026-09-19T13:00:00Z', profile_sha256: digest };
export const findingsBaselineFixture: FindingsScope = { ...identity, requested_window: { scope: 'requested',
  start: '2026-09-18T00:00:00.000Z', end: '2026-09-19T23:59:59.999Z' } };
export const findingsRequest: FindingsRequest = { baseline: findingsBaselineFixture, direction: 'all', evidence_offset: 0, evidence_limit: 50, conversation_ref: null, conversation_offset: 0, conversation_limit: 50 };
const policy = { policy_id: 'synthetic-policy', revision: 'one', sha256: '1'.repeat(64) };
function reportReference(scope: FindingsScope) {
  return { report_publication: scope.publication_id, account_ref: scope.account_ref, conversation_ref: `c1:${'2'.repeat(64)}`,
  message_ref: `m1:${'3'.repeat(64)}`, source_revision: scope.source_revision, source_version_digest: digest, sent_at: '2026-09-19T10:00:00Z', span: null };
}
export const findingsSourceText = '😀 e\u0301 item and item <img>';
export function findingsSource(value: QuestionEvidence): SourceEvidence {
  const points = Array.from(findingsSourceText);
  return { reference: value, text: findingsSourceText, direction: 'inbound', checked_at: '2026-09-19T12:00:00Z',
    location: { conversation_id: 'synthetic-conversation', message_id: 'synthetic-message' },
    browser_span: value.span ? { start: points.slice(0, value.span.start).join('').length, end: points.slice(0, value.span.end).join('').length } : null };
}
export function findingsResponse(request = findingsRequest): FindingsResponse {
  const tasks: FindingsResponse['tasks'] = (['message_topics', 'concept_mentions'] as const).map((task) => ({
    task, task_contract: `${task}.v1`, component_id: 'synthetic-component', component_sha256: digest, taxonomy: policy,
    availability: 'pending', eligible_messages: 7, complete_messages: 2, partial_messages: 1,
    pending_messages: 1, failed_messages: 1, unsupported_messages: 1, uncertain_messages: 1, scan_complete: true,
    rows: [{ category_id: task === 'message_topics' ? 'synthetic-topic' : 'synthetic-mention',
      display_label: task === 'message_topics' ? 'Example topic' : 'synthetic-mention', label_status: task === 'message_topics' ? 'resolved' : 'id_only',
      label_identity_sha256: digest, supporting_messages: 1, supporting_conversations: 1, occurrences: task === 'message_topics' ? 1 : 2,
      complete_supporting_messages: 1, partial_supporting_messages: 0, share_of_complete_messages: 0.5 }],
  }));
  const reference = reportReference(request.baseline);
  const evidence: FindingsResponse['evidence_page']['items'] = [
    ...[{ start: 5, end: 9 }, { start: 14, end: 18 }].map((span) => ({ task: 'concept_mentions' as const, category_id: 'synthetic-mention', assessment: 'complete' as const, reference: { ...reference, span } })),
    { task: 'message_topics', category_id: 'synthetic-topic', assessment: 'complete', reference },
  ];
  const { requested_window, ...publication } = request.baseline;
  return structuredClone({ publication, requested_window, schema_version: 'analytics-findings.v5',
    view: null, navigation: null, category_filter: null,
    task_availability: tasks.map(t => ({ task: t.task, availability: 'declared' as const })), presentation: policy,
    effective_window: { scope: 'effective', start: reference.sent_at, end: reference.sent_at }, direction: request.direction, processing_mode: 'paused', tasks,
    conversation_ref: request.conversation_ref, conversation_page: { offset: request.conversation_offset, limit: request.conversation_limit, total: 1, has_more: false,
      items: request.conversation_offset === 0 ? [{ conversation_ref: reference.conversation_ref, eligible_messages: 7 }] : [] },
    comparison: { availability: 'available', unavailable_reason: null, boundary_policy: 'previous_end_exclusive',
      requested_window: { scope: 'requested', start: new Date(Date.parse(request.baseline.requested_window.start!) * 2 - Date.parse(request.baseline.requested_window.end!)).toISOString(), end: request.baseline.requested_window.start },
      effective_window: { scope: 'effective', start: null, end: null },
      tasks: tasks.map((task) => ({ ...task, availability: 'current', eligible_messages: 0, complete_messages: 0, partial_messages: 0, pending_messages: 0, failed_messages: 0, unsupported_messages: 0, uncertain_messages: 0,
        rows: task.rows.map((row) => ({ ...row, supporting_messages: 0, supporting_conversations: 0, occurrences: 0, complete_supporting_messages: 0, partial_supporting_messages: 0, share_of_complete_messages: null })) })) },
    evidence_page: { offset: request.evidence_offset, limit: request.evidence_limit, total: evidence.length,
      has_more: request.evidence_offset + request.evidence_limit < evidence.length,
      items: evidence.slice(request.evidence_offset, request.evidence_offset + request.evidence_limit) } });
}

export function findingsSubsetResponse(request = findingsRequest,
  declared: FindingsTask['task'][] = ['concept_mentions']): FindingsResponse {
  const value = findingsResponse(request);
  const evidence = findingsResponse({ ...request, evidence_offset: 0, evidence_limit: 100 })
    .evidence_page.items.filter((item) => declared.includes(item.task));
  return { ...value,
    task_availability: (['message_topics', 'concept_mentions'] as const).map((task) => ({
      task, availability: declared.includes(task) ? 'declared' : 'not_declared' })),
    tasks: value.tasks.filter((task) => declared.includes(task.task)),
    comparison: { ...value.comparison, tasks: value.comparison.tasks.filter((task) => declared.includes(task.task)) },
    evidence_page: { ...value.evidence_page, total: evidence.length,
      has_more: request.evidence_offset + request.evidence_limit < evidence.length,
      items: evidence.slice(request.evidence_offset, request.evidence_offset + request.evidence_limit) },
  };
}

export function findingsFilteredResponse(request: FindingsRequest,
  declared: FindingsTask['task'][] = ['message_topics', 'concept_mentions']): FindingsResponse {
  if (!request.category_filter) throw new Error('Category required');
  const value = findingsSubsetResponse(request, declared);
  const evidence = findingsSubsetResponse({ ...request, evidence_offset: 0, evidence_limit: 100 }, declared)
    .evidence_page.items.filter((item) => item.task === request.category_filter!.task && item.category_id === request.category_filter!.category_id);
  return { ...value, category_filter: { ...request.category_filter },
    conversation_page: evidence.length ? value.conversation_page : { ...value.conversation_page, items: [], total: 0, has_more: false },
    evidence_page: { ...value.evidence_page, total: evidence.length,
      has_more: request.evidence_offset + request.evidence_limit < evidence.length,
      items: evidence.slice(request.evidence_offset, request.evidence_offset + request.evidence_limit) } };
}

async function fixtureHash(value: unknown) {
  return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(navigationCanonicalJson(value)))),
    (byte) => byte.toString(16).padStart(2, '0')).join('');
}

export async function groupedFindingsResponse(request: FindingsRequest = { ...findingsRequest, view: 'grouped' }): Promise<FindingsResponse> {
  const value = findingsSubsetResponse({ ...request, evidence_offset: 0, evidence_limit: 100 }, ['message_topics', 'concept_mentions']);
  const topics = value.tasks.find((task) => task.task === 'message_topics')!;
  topics.rows.push({ ...topics.rows[0], category_id: 'synthetic-secondary', display_label: 'Second category' });
  const previous = value.comparison.tasks.find((task) => task.task === 'message_topics')!;
  previous.rows.push({ ...previous.rows[0], category_id: 'synthetic-secondary', display_label: 'Second category' });
  for (const task of [...value.tasks, ...value.comparison.tasks]) for (const row of task.rows) {
    row.label_identity_sha256 = `sha256:${await fixtureHash({ presentation: value.presentation,
      task_contract: task.task_contract, taxonomy: task.taxonomy, category_id: row.category_id,
      display_label: row.display_label, label_status: row.label_status })}`;
  }
  const declaration: NavigationDeclaration = { schema_version: 'nlp-category-navigation.v1', policy_id: 'synthetic.navigation', revision: '1',
    source_presentation: { ...value.presentation },
    bindings: [...value.tasks].sort((a, b) => a.task < b.task ? -1 : 1).map((task) => ({ task: task.task,
      task_contract: task.task_contract, taxonomy: { ...task.taxonomy }, enabled_ids: task.rows.map((row) => row.category_id).sort() })),
    groups: [{ group_id: 'subjects', display_label: 'Subjects', task: 'message_topics', member_ids: ['synthetic-topic', 'synthetic-secondary'] },
      { group_id: 'formats', display_label: 'Formats café 😀', task: 'message_topics', member_ids: ['synthetic-secondary'] }] };
  const evidence = [...value.evidence_page.items,
    { task: 'message_topics' as const, category_id: 'synthetic-secondary', assessment: 'complete' as const, reference: reportReference(request.baseline) }]
    .filter((item) => !request.category_filter || (item.task === request.category_filter.task && item.category_id === request.category_filter.category_id));
  const groupRows = (old: boolean) => declaration.groups.map((group) => ({ group_id: group.group_id, task: group.task,
    supporting_messages: old ? 0 : 1, supporting_conversations: old ? 0 : 1,
    complete_supporting_messages: old ? 0 : 1, partial_supporting_messages: 0, share_of_complete_messages: old ? null : 0.5 }));
  return { ...value, view: 'grouped', category_filter: request.category_filter ? { ...request.category_filter } : null,
    navigation: { availability: 'available', declaration,
      policy: { policy_id: declaration.policy_id, revision: declaration.revision, sha256: await fixtureHash(declaration) },
      current: groupRows(false), previous: groupRows(true) },
    conversation_page: { ...value.conversation_page, limit: request.conversation_limit, offset: request.conversation_offset,
      ...(!evidence.length ? { total: 0, items: [], has_more: false } : {}) },
    evidence_page: { offset: request.evidence_offset, limit: request.evidence_limit, total: evidence.length,
      has_more: request.evidence_offset + request.evidence_limit < evidence.length,
      items: evidence.slice(request.evidence_offset, request.evidence_offset + request.evidence_limit) } };
}
