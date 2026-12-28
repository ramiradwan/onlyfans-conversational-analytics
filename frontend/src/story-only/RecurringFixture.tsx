/** A synthetic report that can publish a new page while a reader is using the previous one. */
import { Box } from '@mui/material';
import { useEffect, useMemo, useState } from 'react';

import { storyAnalyticsState } from './analyticsFixtures';
import { findingsAccount, findingsSource, identity } from './findingsFixtures';
import { findingsScope } from '../analytics/findingsPublication';
import { parseRecurringReport, type RecurringMentionsClient, type RecurringReportRequest } from '../analytics/recurringMentions';
import { AnalyticsPresentation } from '../components/analytics/AnalyticsPresentation';
import { RecurringMentionsReport } from '../components/analytics/RecurringMentionsReport';

const phrases = [
  ['studio workshop', 'Are you doing another studio workshop this summer? I’d book a spot right away.'],
  ['longer videos', 'I miss the longer videos you used to make on Sundays.'],
  ['morning posts', 'Honestly? The morning posts. Best start to my day.'],
  ['gallery display', 'When does the gallery display open?'],
  ['Lisbon', 'Are you still going to Lisbon in July?'],
  ['Tuesday class', 'Is there room in the Tuesday class?'],
  ['birthday', 'It’s my birthday on Friday, any plans for a party?'],
  ['playlist', 'Could you share the playlist from your last video?'],
  ['autumn painting and pottery retreat', 'Is there a date for the autumn painting and pottery retreat?'],
];
const names = ['Riley 🌙 night shift', 'sammyc_87', '✨ J-Blake ✨ here since day one, still the biggest fan 🏔️',
  'u48213377', '🌸 Casey 🌸 (be nice, I’m shy)', 'Big Mo 💙', 'taylor.q', 'Morgan'];
const workshop = [phrases[0][1], 'How long was the last studio workshop? Thinking of coming next time.',
  'The studio workshop was the best evening I’ve had in months.', 'Could you film a studio workshop for those of us who live too far away?',
  'I’m a complete beginner. Would a studio workshop still work for me?', 'That studio workshop photo with everyone’s hands covered in clay, love it.'];
const hex = (n: number) => n.toString(16).padStart(64, '0');

function fixture(state: string) {
  const reading = ['first', 'reading', 'arrival'].includes(state);
  const revision = state === 'first' ? 1 : state === 'reading' ? 2 : state === 'arrival' ? 3 : 4;
  const publication = { ...identity, publication_revision: revision, cut_at: '2026-06-12T12:00:00Z',
    publication_id: String(revision) + identity.publication_id.slice(1) };
  const baseline = findingsScope(publication);
  const processed = !reading ? 1284 : state === 'arrival' ? 644 : state === 'reading' ? 540 : 35;
  const progress = reading ? { title: 'Reading each message', total: 1284, processed, estimate: 'About 20 minutes left' }
    : state === 'done' ? { title: 'Your report is ready', complete: true, total: 1284, processed: 1284 } : undefined;
  const count = state === 'empty' || state === 'first' ? 0 : state === 'reading' ? 4 : state === 'arrival' ? 5 : state === 'many' ? 32 : 8;
  const rows = Array.from({ length: count }, (_, i) => {
    const [literal_key, first] = phrases[i] ?? [`workshop ${i}`, `Is workshop ${i} open?`];
    const supporting_senders = reading ? (i === 4 ? 6 : 5 - i) : Math.max(2, 8 - i);
    const subject_id = i + 1;
    const messages = names.slice(0, supporting_senders).flatMap((conversation_title, fan) => {
      const extra = i === 0 ? [1, 0, 2, 0, 0, 1][fan] ?? 0 : 0;
      return Array.from({ length: extra + 1 }, (_, older) => {
        const id = subject_id * 100 + fan * 10 + older;
        const text = older ? `Is there a date for the ${literal_key}?` : (!i && workshop[fan]) || (fan ? `I love the ${literal_key}!` : first);
        const start = text.indexOf(literal_key), span = { start, end: start + literal_key.length };
        return { subject_id, literal_key, assessment: 'complete' as const, conversation_title, text,
          speaker_ref: 'p1:' + hex(fan), additional_messages: older ? 0 : extra, browser_span: span,
          reference: { report_publication: publication.publication_id, account_ref: publication.account_ref, source_revision: publication.source_revision,
            conversation_ref: 'c1:' + hex(fan), message_ref: 'm1:' + hex(id), source_version_digest: 'sha256:' + hex(id),
            sent_at: new Date(Date.UTC(2026, 5, 12 - fan * 3 - older, 9 + fan, 41 - fan)).toISOString(), span } };
      });
    });
    const row = { subject_id, literal_key, supporting_senders, supporting_messages: messages.length, occurrences: messages.length };
    return { row, messages, preview: messages[0] };
  });
  rows.sort(({ row: a }, { row: b }) => b.supporting_senders - a.supporting_senders
    || b.supporting_messages - a.supporting_messages || a.literal_key.localeCompare(b.literal_key, 'en'));
  const all = rows.flatMap(r => r.messages);
  const base = { publication, normalization_sha256: 'sha256:' + hex(2), availability: 'available' as const, unavailable_reason: null,
    requested_window: { scope: 'requested' as const, start: new Date(Date.parse(publication.cut_at) - 90 * 86400000).toISOString(), end: publication.cut_at },
    effective_window: { scope: 'effective' as const, start: '2026-03-15T10:00:00Z', end: '2026-06-12T09:41:00Z' },
    coverage: { eligible_messages: 1284, complete_messages: processed, partial_messages: 0, pending_messages: 1284 - processed,
      failed_messages: 0, uncertain_messages: 0, unsupported_messages: 0, scan_complete: true, unrepresentable_occurrences: 0 } };
  function page<T>(items: T[], cursor: string | null, limit: number) {
    const start = Number(cursor), end = start + limit;
    return { cursor, limit, total: items.length, has_more: end < items.length, next_cursor: end < items.length ? String(end) : null, items: items.slice(start, end) };
  }
  function report(request: RecurringReportRequest) {
    const row_page = page(rows.map(({ row, preview }) => ({ ...row, preview })), request.rowCursor, request.limit);
    const subject_id = request.subjectId ?? row_page.items[0]?.subject_id ?? null;
    const messages = rows.find(r => r.row.subject_id === subject_id)?.messages ?? [];
    const speaker_ref = request.speakerRef ?? null;
    const items = speaker_ref ? messages.filter(m => m.speaker_ref === speaker_ref).slice(1)
      : messages.filter((m, i) => m.speaker_ref !== messages[i - 1]?.speaker_ref);
    return parseRecurringReport({ ...base, schema_version: 'analytics-recurring-mentions.v4', subject_id, speaker_ref, expires_at: null,
      row_page, evidence_page: page(items, request.evidenceCursor, request.evidenceLimit ?? request.limit) }, request);
  }
  const client: RecurringMentionsClient = {
    capability: async () => null, report: async request => report(request),
    exportPage: async request => ({ ...base, schema_version: 'analytics-recurring-export.v1', subject_id: null,
      row_page: page(rows.map(r => r.row), request.rowCursor, request.limit),
      evidence_page: page(all.map(({ subject_id, literal_key, assessment, reference }) => ({ subject_id, literal_key, assessment, reference })),
        request.evidenceCursor, request.evidenceLimit ?? request.limit) }),
    evidence: async reference => {
      const item = all.find(m => m.reference.message_ref === reference.message_ref)!;
      return { ...findingsSource(reference, { text: item.text, browser_span: item.browser_span }), conversation_title: item.conversation_title };
    },
  };
  return { client, baseline, progress, preparing: Boolean(progress), initialPage: report({ baseline, subjectId: null, normalization: null, rowCursor: null, evidenceCursor: null, limit: 20 }) };
}

export function RecurringFixture() {
  const [state, setState] = useState(new URLSearchParams(location.search).get('state') ?? 'ready');
  useEffect(() => {
    const publish = (e: Event) => setState((e as CustomEvent<string>).detail);
    window.addEventListener('recurring:publish', publish);
    return () => window.removeEventListener('recurring:publish', publish);
  }, []);
  const props = useMemo(() => fixture(state), [state]);
  return <Box component="main" sx={{ display: 'flex', height: '100dvh', px: { xs: 2, md: 4 }, pt: 2 }}>
    <AnalyticsPresentation state={storyAnalyticsState('baseline')} dateRange={null} onDateRangeChange={() => undefined}
      questions={<></>} findings={<></>}
      recurringMentions={<RecurringMentionsReport account={findingsAccount} onRefreshBaseline={() => undefined} {...props} />} />
  </Box>;
}
