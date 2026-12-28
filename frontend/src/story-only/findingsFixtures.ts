/** STORY ONLY: invented response and source text for isolated visual inspection. */
import type { AccountRef } from '../analytics/analyticsContract';
import { navigationCanonicalJson, type FindingsRequest, type FindingsResponse, type FindingsTask, type NavigationDeclaration } from '../analytics/findingsContract';
import type { FindingsScope } from '../analytics/findingsPublication';
import type { QuestionEvidence, EvidenceContext } from '../analytics/questionContract';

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
export function findingsSource(reference: QuestionEvidence, overrides: Partial<EvidenceContext['items'][number]> = {}): EvidenceContext {
  const { span } = reference;
  const points = Array.from(findingsSourceText);
  return { schema_version: 'analytics-evidence-context.v3', expires_at: '2099-12-31T23:59:59Z', reference, conversation_title: 'Riley Morgan',
    checked_at: '2026-09-19T12:00:00Z', anchor_index: 0, has_earlier_stored_items: false, has_later_stored_items: false,
    location: { conversation_id: 'synthetic-conversation', message_id: 'synthetic-message' },
    items: [{ reference, text: findingsSourceText, direction: 'inbound',
      browser_span: span ? { start: points.slice(0, span.start).join('').length, end: points.slice(0, span.end).join('').length } : null,
      ...overrides }] };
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

const names = ['Custom requests', 'Prices and bundles', 'Travel plans', 'When you’re online',
  'Feedback on recent posts, favourite photo sets and ideas for what to make next', 'Compliments',
  'Birthdays and holidays', 'Music and shows', 'Pets', 'Tech problems', 'Merch and shipping', 'Refunds'];
const mentions = ['Places', 'Days and times', 'Food and drinks', 'Animals', 'Songs and artists', 'Sports'];
const longName = 'Custom content requests, pricing details, and delivery expectations for scheduled sessions';

export async function topicStory(request: FindingsRequest, state: string) {
  const value = await groupedFindingsResponse(request);
  const partly = state === 'partly';
  const reading = ['reading', 'paused', 'scanning', 'waiting'].includes(state);
  const empty = ['empty', 'waiting', 'unread', 'none'].includes(state);
  const total = state === 'none' ? 0 : empty ? 38 : 1284;
  const full = partly ? 1180 : empty && state !== 'empty' ? 0 : reading ? 412 : total;
  value.processing_mode = state === 'paused' ? 'paused' : 'enabled';
  value.effective_window = { ...request.baseline.requested_window, scope: 'effective' };
  const nav = value.navigation!;
  const declaration = nav.declaration!;
  for (const [i, task] of value.tasks.entries()) {
    const earlier = value.comparison.tasks[i];
    const topic = !i;
    const amounts = topic ? (reading ? [103,70,37,31,22,21,9,6,0,2] : partly ? [283,212,106,95,71,59,35,24,12,4] : [310,231,116,104,77,64,39,26,13,5])
      : reading ? [58,47,22,9,6] : partly ? [162,139,65,27,18] : [180,150,71,30,20];
    const old = topic ? [182,210,0,83,41,72,31,22,20,11,9] : [110,124,50,4,23,5];
    if (state === 'tie') amounts[1] = amounts[0];
    Object.assign(task, { eligible_messages: total, complete_messages: full, partial_messages: partly ? 37 : full && reading ? 9 : 0,
      failed_messages: partly ? 41 : full && reading ? 8 : state === 'unread' ? total : 0,
      unsupported_messages: partly ? 18 : full && reading ? 3 : 0, uncertain_messages: partly ? 8 : full && reading ? 2 : 0,
      pending_messages: reading ? full ? 850 : total : 0, scan_complete: state !== 'scanning',
      availability: reading ? 'pending' : full < total ? 'partial' : 'current' });
    earlier.complete_messages = earlier.eligible_messages = 1000;
    task.rows = await Promise.all((topic ? names : mentions).map(async (name, j) => {
      const count = empty ? 0 : amounts[j] ?? 0;
      const partial = count && (partly || reading) && j < 3 ? [partly ? 4 : 2, partly ? 3 : 1, 1][j] : 0;
      const category_id = (topic ? 'topic-' : 'mention-') + j;
      const hidden = state === 'unnamed' && !j;
      const display_label = hidden ? category_id : !j && state === 'long' ? longName : name;
      const label_status = hidden ? 'id_only' as const : 'resolved' as const;
      const label = { category_id, display_label, label_status };
      return { ...label, label_identity_sha256: 'sha256:' + await fixtureHash({ presentation: value.presentation,
        task_contract: task.task_contract, taxonomy: task.taxonomy, ...label }),
        supporting_messages: count + partial, supporting_conversations: count ? (j === 2 || (state === 'one' && !j)) ? 1
          : Math.min(count, (reading ? [19,24] : partly ? [39,52] : [42,57])[j] ?? 5) : 0,
        occurrences: count + partial + (!topic && count ? 4 : 0), complete_supporting_messages: count,
        partial_supporting_messages: partial, share_of_complete_messages: full ? count / full : null };
    }));
    earlier.rows = task.rows.map((row, j) => ({ ...row, supporting_messages: old[j] ?? 0, supporting_conversations: old[j] ? 1 : 0,
      occurrences: old[j] ?? 0, complete_supporting_messages: old[j] ?? 0, partial_supporting_messages: 0, share_of_complete_messages: (old[j] ?? 0) / 1000 }));
    declaration.bindings.find(b => b.task === task.task)!.enabled_ids = task.rows.map(r => r.category_id).sort();
  }
  declaration.groups = ['Buying', 'Getting to know you', 'Your content'].map((display_label, i) => ({
    display_label, group_id: 'group-' + i, task: 'message_topics', member_ids: [[0,1,10,11],[2,3,5,6,7,8],[4,0,9]][i].map(j => 'topic-' + j),
  }));
  nav.policy!.sha256 = await fixtureHash(declaration);
  const groups = (task: FindingsTask) => declaration.groups.map(({ group_id, member_ids }) => {
    const members = task.rows.filter(r => member_ids.includes(r.category_id));
    const max = (key: 'complete_supporting_messages' | 'partial_supporting_messages' | 'supporting_conversations') => Math.max(...members.map(r => r[key]));
    const count = max('complete_supporting_messages'), partial = max('partial_supporting_messages');
    return { task: task.task, group_id, complete_supporting_messages: count, partial_supporting_messages: partial,
      supporting_messages: count + partial, supporting_conversations: max('supporting_conversations'),
      share_of_complete_messages: task.complete_messages ? count / task.complete_messages : null };
  });
  nav.current = groups(value.tasks[0]);
  nav.previous = groups(value.comparison.tasks[0]);
  const filter = request.category_filter ?? { task: 'message_topics', category_id: 'topic-0' };
  const entry = value.tasks.find(t => t.task === filter.task)!.rows.find(r => r.category_id === filter.category_id)!;
  const { evidence_offset: offset, evidence_limit: limit } = request;
  const reference = reportReference(request.baseline);
  value.evidence_page = { offset, limit, total: entry.occurrences, has_more: offset + limit < entry.occurrences,
    items: Array.from({ length: Math.min(entry.occurrences - offset, limit) }, (_, i) => {
      const index = offset + i;
      const mention = filter.task === 'concept_mentions';
      const n = mention ? index - Math.min(4, Math.ceil(index / 2)) : index;
      return { ...filter, assessment: n < entry.partial_supporting_messages ? 'partial' : 'complete',
        reference: { ...reference, sent_at: new Date(Date.parse(value.effective_window.end!) - (n + 1) * 3890000).toISOString(),
          message_ref: ('m1:' + n.toString(16).padStart(64, '0')) as typeof reference.message_ref,
          ...(mention && { span: index < 8 && index % 2 ? { start: 14, end: 18 } : { start: 5, end: 9 } }) } };
    }) };
  return value;
}
