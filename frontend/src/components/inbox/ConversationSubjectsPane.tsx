
import { Box, Button, Paper, Skeleton, Stack, Typography } from '@mui/material';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';

import {
  createConversationSubjectsClient, type ConversationSubjectMention, type ConversationSubjectsReport,
} from '../../analytics/conversationSubjects';
import { reportPin, samePublication, type FindingsPublication } from '../../analytics/findingsPublication';
import { formatDateLabel } from '../../analytics/formatAnalytics';
import { literalKey, subjectKey } from '../../analytics/literalsContract';
import { evidenceKey, expectedAccountRef, type EvidenceContext, type ReportEvidence, type SourceEvidence } from '../../analytics/questionContract';
import { savedPhraseGroupingUnavailable, savedReportReadError } from '../../analytics/recurringMentions';
import { useStartupMessage } from '../../hooks/useStartupMessage';
import { contextFailure, messageUnavailable, QuestionApiError, quoteFailure } from '../../services/questionApi';
import { analyticsStore, analyticsStoreActions, type AnalyticsStoreState } from '../../store/analyticsStore';
import { messagePreview } from '../../utils/sanitizeMessageHtml';
import { MentionEvidenceDialog } from '../analytics/MentionEvidenceDialog';
import { BoundedSummary } from '../ui/ReservedRegion';
import { StartupStatus } from '../ui/StartupStatus';

type Subject = ConversationSubjectsReport['row_page']['items'][number];
type Props = { account: string; conversationId: string; baseline: FindingsPublication | null;
  readiness: AnalyticsStoreState['publicationStatus']; checkingAccess?: boolean };
type SourceSelection = {
  source: SourceEvidence | null; sourceError: string | null; retrySource?: () => void;
  sourceContext?: EvidenceContext; contextLoading?: boolean; contextError?: string;
};
type QuoteOrigin = { key: string; scrollTop: number; offset: number };

function quoteKey({ reference, next }: ConversationSubjectMention, control: 'phrase' | 'next') {
  const { account_ref, conversation_ref, message_ref, span } = reference;
  return JSON.stringify([account_ref, conversation_ref, message_ref, span?.start, span?.end,
    control, control === 'next' ? next.reference?.message_ref : null]);
}

function quoteOrigin(button: HTMLButtonElement, key: string): QuoteOrigin {
  const pane = button.closest<HTMLElement>('[data-reading-viewport]')!;
  return {
    key, scrollTop: pane.scrollTop, offset: button.getBoundingClientRect().top - pane.getBoundingClientRect().top,
  };
}

const number = new Intl.NumberFormat();
const nextStatus = {
  none_yet: 'Nothing from you after this in this report',
  not_within: 'Nothing from you in the next 20 messages',
  unreadable: 'The next message from you could not be opened.',
} as const;

const unavailableStatus = {
  participant_unavailable: 'The fan for this conversation could not be identified.',
  no_saved_sources: 'No saved messages are available for this conversation.',
  assessment_incomplete: 'Too few messages have been read to show what this fan mentioned.',
  task_not_declared: savedPhraseGroupingUnavailable,
  not_prepared: savedPhraseGroupingUnavailable,
  capacity: savedPhraseGroupingUnavailable,
} as const;

function expired(report: ConversationSubjectsReport) {
  return report.expires_at !== null && Date.parse(report.expires_at) <= Date.now();
}

function sourceRefused(error: unknown) {
  return error instanceof QuestionApiError && error.invalidatesReport;
}

export function FanReportCard({ children }: { children: React.ReactNode }) {
  return <Paper component="section" aria-label="What this fan raised" elevation={0}
    sx={{ p: 2, flex: 1, minWidth: 0, minHeight: 0, display: 'flex', flexDirection: 'column', gap: 1, fontVariantNumeric: 'tabular-nums' }}>
    <Typography component="h2" variant="h6">What this fan raised</Typography>
    <Box sx={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)', gridTemplateRows: 'minmax(0, 1fr)', minHeight: 0 }}>
      {children}
    </Box>
  </Paper>;
}

export function ConversationSubjectsPane({ account, conversationId, baseline, readiness, checkingAccess }: Props) {
  const client = useMemo(() => createConversationSubjectsClient(), []);
  const [report, setReport] = useState<ConversationSubjectsReport | null>(null);
  const currentReport = report && baseline && samePublication(report.publication, baseline) ? report : null;
  const replacing = Boolean(report && !currentReport);
  const [subjects, setSubjects] = useState<Subject[]>([]);
  const [loading, setLoading] = useState(Boolean(baseline));
  const [attempt, setAttempt] = useState(0);
  const [error, setError] = useState(false);
  const [selection, setSelection] = useState<SourceSelection | null>(null);
  const [refused, setRefused] = useState(false);
  const [returnTo, setReturnTo] = useState<QuoteOrigin | null>(null);
  const returnButton = useRef<HTMLButtonElement>(null);
  const [following, setFollowing] = useState<ReadonlyMap<string, string>>(new Map());
  const resolvedFollowing = useRef(new Set<string>());
  const pages = useRef(1);
  const scroll = useRef<HTMLDivElement>(null);
  const anchor = useRef<{ label: string; top: number } | null>(null);
  const pending = useRef<AbortController | null>(null);
  const quote = useRef<{ controller: AbortController; origin: QuoteOrigin } | null>(null);
  const expanding = useRef<AbortController | null>(null);
  const previews = useRef<AbortController | null>(null);

  const clearRefusedReport = useCallback((publication?: FindingsPublication) => {
    pending.current?.abort();
    pending.current = null;
    quote.current?.controller.abort();
    previews.current?.abort();
    resolvedFollowing.current.clear();
    setReport(null);
    setSubjects([]);
    setFollowing(new Map());
    setSelection(null);
    setLoading(Boolean(publication));
    setError(!publication);
    if (!publication) {
      pages.current = 1;
      void analyticsStoreActions.refreshFindings();
      return;
    }
    setRefused(true);
    const controller = new AbortController();
    pending.current = controller;
    void analyticsStoreActions.refreshFindings().then(() => {
      if (controller.signal.aborted) return;
      const current = analyticsStore.getState().publication;
      // The store keeps the same publication object when the report is still available.
      if (current && samePublication(current, publication)) setAttempt(previous => previous + 1);
    });
  }, []);

  useLayoutEffect(() => {
    setSelection(null);
    if (quote.current) {
      setReport(null);
      setSubjects([]);
    }
    resolvedFollowing.current.clear();
    setFollowing(new Map());
    setError(false);
    if (!baseline) {
      setReport(null);
      setSubjects([]);
      pages.current = 1;
      setLoading(false);
      void analyticsStoreActions.refreshFindings();
      return;
    }
    const controller = new AbortController();
    pending.current = controller;
    setLoading(true);
    void (async () => {
      if (await expectedAccountRef(account) !== baseline.account_ref) throw new Error('The account changed.');
      if (controller.signal.aborted) return;
      let page = await client.read({ baseline, conversationId }, controller.signal);
      const rows = [...page.row_page.items];
      const seen = new Set(rows.map(row => row.subject_id));
      let count = 1;
      // Use only cursors from the new report and replace the loaded pages together.
      while (count < pages.current && page.row_page.next_cursor && page.normalization_sha256) {
        if (controller.signal.aborted) return;
        if (expired(page)) { clearRefusedReport(); return; }
        page = await client.read({ baseline, conversationId, rowCursor: page.row_page.next_cursor,
          normalization: page.normalization_sha256 }, controller.signal);
        for (const row of page.row_page.items) {
          if (seen.has(row.subject_id)) throw new Error('The subject page changed.');
          seen.add(row.subject_id);
          rows.push(row);
        }
        count++;
      }
      if (controller.signal.aborted) return;
      if (expired(page)) { clearRefusedReport(); return; }
      const node = scroll.current;
      if (node && node.scrollTop > 0) {
        const first = [...node.querySelectorAll<HTMLElement>('[data-subject]')].find(row =>
          row.getBoundingClientRect().bottom > node.getBoundingClientRect().top);
        if (first) anchor.current = { label: first.dataset.subject!, top: first.getBoundingClientRect().top };
      }
      pages.current = count;
      setReport(page);
      setSubjects(rows);
    })().catch(() => {
      if (!controller.signal.aborted) clearRefusedReport();
    }).finally(() => {
      if (pending.current === controller) pending.current = null;
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => {
      pending.current?.abort();
      quote.current?.controller.abort();
      previews.current?.abort();
    };
  }, [account, attempt, baseline, clearRefusedReport, client, conversationId]);

  useLayoutEffect(() => {
    const node = scroll.current;
    const saved = anchor.current;
    anchor.current = null;
    if (!node || !saved) return;
    const row = [...node.querySelectorAll<HTMLElement>('[data-subject]')].find(item => item.dataset.subject === saved.label);
    if (row) node.scrollTop += row.getBoundingClientRect().top - saved.top;
  }, [subjects]);

  useLayoutEffect(() => {
    const pane = scroll.current;
    if (!returnTo || !pane) return;
    const active = document.activeElement;
    const canFocus = active === document.body || active === pane;
    if (loading || replacing) {
      if (canFocus) pane.focus({ preventScroll: true });
      return;
    }
    const target = returnButton.current;
    pane.scrollTop = returnTo.scrollTop;
    if (target) pane.scrollTop += target.getBoundingClientRect().top - pane.getBoundingClientRect().top - returnTo.offset;
    if (canFocus) (target ?? pane).focus({ preventScroll: true });
    setReturnTo(null);
  }, [returnTo, loading, replacing]);

  useLayoutEffect(() => {
    const expiry = currentReport?.expires_at;
    if (!expiry) return;
    const deadline = Date.parse(expiry);
    let timer: ReturnType<typeof setTimeout>;
    let active = true;
    function checkExpiry() {
      if (!active) return;
      const remaining = deadline - Date.now();
      if (remaining <= 0) clearRefusedReport();
      else timer = setTimeout(checkExpiry, Math.min(remaining, 2_147_483_647));
    }
    checkExpiry();
    return () => { active = false; clearTimeout(timer); };
  }, [clearRefusedReport, currentReport]);

  useEffect(() => {
    const controller = new AbortController();
    previews.current = controller;
    const seen = new Set<string>();
    void (async () => {
      for (const row of subjects) {
        for (const mention of row.mentions) {
          if (controller.signal.aborted) return;
          const ref = mention.next.reference;
          if (!ref) continue;
          const key = evidenceKey(ref);
          if (seen.has(key) || resolvedFollowing.current.has(key)) continue;
          seen.add(key);
          try {
            const source = await client.evidence(ref, controller.signal);
            if (!controller.signal.aborted && source.direction === 'outbound') {
              resolvedFollowing.current.add(key);
              const preview = messagePreview(source.text).slice(0, 256) || 'This message has no text.';
              setFollowing(previous => new Map(previous).set(key, preview));
            }
          } catch (failure) {
            if (controller.signal.aborted) return;
            if (failure instanceof QuestionApiError && failure.missingEvidence) {
              // A missing reply alone does not establish that the report changed.
              await analyticsStoreActions.refreshFindings();
            } else if (sourceRefused(failure)) clearRefusedReport();
          }
        }
      }
    })();
    return () => controller.abort();
  }, [clearRefusedReport, client, subjects]);

  async function showMore() {
    const rowCursor = report?.row_page.next_cursor;
    const normalization = report?.normalization_sha256;
    if (!baseline || pending.current || !report?.row_page.has_more || !rowCursor || !normalization) return;
    const controller = new AbortController();
    pending.current = controller;
    setLoading(true);
    setError(false);
    try {
      const page = await client.read({ baseline, conversationId, rowCursor, normalization }, controller.signal);
      if (controller.signal.aborted) return;
      if (expired(page) || page.availability !== 'available') { clearRefusedReport(); return; }
      const existing = new Set(subjects.map(row => row.subject_id));
      if (page.row_page.items.some(row => existing.has(row.subject_id))) throw new Error('The subject page changed.');
      pages.current += 1;
      setSubjects(previous => [...previous, ...page.row_page.items]);
      setReport(page);
    } catch {
      if (!controller.signal.aborted) clearRefusedReport();
    } finally {
      if (pending.current === controller) pending.current = null;
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  async function openSource(reference: ReportEvidence, origin: QuoteOrigin, mention?: ConversationSubjectMention, retried = false) {
    quote.current?.controller.abort();
    const controller = new AbortController();
    quote.current = { controller, origin };
    setSelection({ source: null, sourceError: null });
    try {
      const source = await client.evidence(reference, controller.signal);
      const span = source.browser_span;
      if (mention ? source.direction !== 'inbound' || !span
        || literalKey(source.text.slice(span.start, span.end)) !== mention.literal_key : source.direction !== 'outbound') {
        throw new Error('The saved message changed.');
      }
      if (!controller.signal.aborted) setSelection({ source, sourceError: null });
    } catch (failure) {
      if (controller.signal.aborted) return;
      if (sourceRefused(failure)) clearRefusedReport();
      else setSelection({ source: null, ...quoteFailure(failure, retried ? undefined : () => { if (!controller.signal.aborted) void openSource(reference, origin, mention, true); }) });
    }
  }

  async function showContext() {
    if (!quote.current) return;
    const { controller } = quote.current;
    const source = selection?.source;
    if (controller.signal.aborted || expanding.current === controller
      || !source || selection.sourceContext || !currentReport || !('report_publication' in source.reference)
      || source.reference.report_publication !== currentReport.publication.publication_id) return;
    expanding.current = controller;
    setSelection({ source, sourceError: null, contextLoading: true });
    try {
      const request = { reference: source.reference, ...reportPin(currentReport.publication), before: 5, after: 5 };
      const sourceContext = await client.context(request, source, controller.signal);
      if (!controller.signal.aborted) setSelection({ source, sourceError: null, sourceContext });
    } catch (failure) {
      if (controller.signal.aborted) return;
      if (sourceRefused(failure)) {
        clearRefusedReport(currentReport.publication);
      } else {
        setSelection({ source, sourceError: null, ...contextFailure(failure) });
      }
    } finally {
      if (expanding.current === controller) expanding.current = null;
    }
  }

  async function retry() {
    await analyticsStoreActions.refreshFindings();
    if (baseline) setAttempt(previous => previous + 1);
  }

  const startup = useStartupMessage('report');
  const start = report?.effective_window.start;
  const status = error ? savedReportReadError
    : report?.unavailable_reason ? unavailableStatus[report.unavailable_reason]
      : checkingAccess ? 'Checking report access…'
      : !baseline ? readiness === 'unavailable' ? savedPhraseGroupingUnavailable : 'This fills in once your report is ready.'
        : loading && !report ? 'Finding mentions…' : '';
  return <FanReportCard>
    {startup && <StartupStatus message={startup} variant="body2" sx={{ gridArea: '1 / 1' }} />}
    {!startup && replacing && <Typography role="status" variant="body2" sx={{ gridArea: '1 / 1' }}>Finding mentions…</Typography>}
    <Box ref={scroll} tabIndex={-1} data-reading-viewport inert={replacing} aria-busy={loading} data-reserved-region="conversation-subjects-content" data-region-role="scroll"
      sx={{ gridArea: '1 / 1', minHeight: 0, overflowY: 'auto', scrollbarGutter: 'stable', visibility: startup || replacing ? 'hidden' : 'visible' }}>
      <Typography role="status" variant="body2">{status}</Typography>
      {(error || (!baseline && readiness === 'unavailable')) &&
        <Button size="small" onClick={() => void retry()}>Try again</Button>}
      {loading && !report && <Stack spacing={2} aria-hidden="true">
        {[0, 1, 2].map(row => <Stack key={row} spacing={0.5}>
          <Skeleton variant="text" width="70%" height={24} />
          <Skeleton variant="text" width="55%" height={20} />
          <Skeleton variant="rounded" height={56} />
        </Stack>)}
      </Stack>}
      {subjects.map(row => <Stack data-subject={subjectKey(row.label)} key={row.subject_id} spacing={0.5} sx={{ mb: 1 }}>
        <Typography component="h3" variant="subtitle1" sx={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{row.label}</Typography>
        <Typography variant="body2" color="text.secondary">
          {number.format(row.occurrences)} {row.occurrences === 1 ? 'time' : 'times'} · last {formatDateLabel(row.last_seen)}
        </Typography>
        <Box component="ul" sx={{ listStyle: 'none', p: 0, m: 0 }}>
          {row.mentions.map((mention, index) => {
            const { state, reference: ref } = mention.next;
            const phraseKey = quoteKey(mention, 'phrase');
            const nextKey = quoteKey(mention, 'next');
            const preview = ref && following.get(evidenceKey(ref));
            return <Box component="li" key={evidenceKey(mention.reference)} sx={{ minWidth: 0, mb: 1 }}>
              <Button size="small" aria-label={`${mention.literal_key} · ${formatDateLabel(mention.sent_at)} · Quote ${index + 1}`} sx={{ textAlign: 'left', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', maxWidth: '100%' }}
                ref={returnTo?.key === phraseKey ? returnButton : undefined}
                onClick={event => void openSource(mention.reference, quoteOrigin(event.currentTarget, phraseKey), mention)}>
                {mention.literal_key} · {formatDateLabel(mention.sent_at)}
              </Button>
              {ref ? <>
                <Button size="small" aria-label={`Next from you after ${mention.literal_key} · Quote ${index + 1}`}
                  ref={returnTo?.key === nextKey ? returnButton : undefined}
                  onClick={event => void openSource(ref, quoteOrigin(event.currentTarget, nextKey))}>Next from you</Button>
                <Typography variant="body2" noWrap sx={{ height: '1.25rem', px: 0.5 }}>
                  {preview && <BoundedSummary text={preview} maximum={80} />}
                </Typography>
              </> : <Typography variant="body2" sx={{ px: 0.5 }}>{nextStatus[state]}</Typography>}
            </Box>;
          })}
        </Box>
      </Stack>)}
      {report?.availability === 'available' && start && (
        subjects.length === 0 ? <Typography variant="body2">Nothing found in messages read since {formatDateLabel(start)}</Typography>
          : <Typography variant="body2" color="text.secondary">Covers messages since {formatDateLabel(start)}</Typography>
      )}
      {report?.row_page.has_more && <Button disabled={loading} onClick={() => void showMore()}>{loading ? 'Loading…' : 'Show more'}</Button>}
    </Box>
    <MentionEvidenceDialog state={{ ...selection, source: selection?.source ?? null,
      sourceLoading: Boolean(selection && !selection.source && !selection.sourceError),
      sourceError: refused ? messageUnavailable : selection?.sourceError ?? null }}
    actions={{ showContext, closeSource: () => {
      quote.current?.controller.abort();
      setSelection(null);
      if (refused) setRefused(false);
      else quote.current = null;
    } }}
    onExited={() => {
      if (!quote.current || selection || refused) return;
      setReturnTo(quote.current.origin);
      quote.current = null;
    }} />
  </FanReportCard>;
}
