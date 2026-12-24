
import { Box, Button, Paper, Stack, Typography } from '@mui/material';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';

import {
  createConversationSubjectsClient, refusedReport, type ConversationSubjectMention, type ConversationSubjectsReport,
} from '../../analytics/conversationSubjects';
import { FindingsClientError } from '../../analytics/findingsClient';
import { reportPin, type FindingsPublication } from '../../analytics/findingsPublication';
import { formatDateLabel } from '../../analytics/formatAnalytics';
import { literalKey, subjectKey } from '../../analytics/literalsContract';
import { evidenceKey, type EvidenceContext, type ReportEvidence, type SourceEvidence } from '../../analytics/questionContract';
import { savedPhraseGroupingUnavailable } from '../../analytics/recurringMentions';
import { useRenewedSource, useReportReset, useResultLayout, useSavedResults, useStartupState } from '../../hooks/useStartupMessage';
import { contextFailure, messageUnavailable, QuestionApiError, quoteFailure } from '../../services/questionApi';
import { readiness as startupReadiness, resultVersion } from '../../services/startupReadiness';
import { analyticsStoreActions, type AnalyticsStoreState } from '../../store/analyticsStore';
import { ResultRead } from '../../store/resultRead';
import { messagePreview } from '../../utils/sanitizeMessageHtml';
import { MentionEvidenceDialog } from '../analytics/MentionEvidenceDialog';
import { BoundedSummary } from '../ui/ReservedRegion';
import { ResultSlot } from '../ui/ResultSlot';
import { SubjectShapes } from '../ui/Skeletons';
import { StartupStatus, WaitingWords } from '../ui/StartupStatus';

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

/** The same saved message has the same text in every report. */
function previewKey({ message_ref, source_version_digest }: ReportEvidence) {
  return message_ref + source_version_digest;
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
  const [repeats] = useState(() => new ResultRead('fan'));
  // Without a report of the account there is nothing to read. A removal only renews it.
  const absent = !baseline && readiness !== 'renewing';
  const newest = useResultLayout(baseline?.publication_id ?? null, '');
  const [report, setReport] = useState<ConversationSubjectsReport | null>(null);
  const [subjects, setSubjects] = useState<Subject[]>([]);
  const [loading, setLoading] = useState(!absent);
  const [adding, setAdding] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [error, setError] = useState<'repeating' | 'final' | null>(null);
  const [selection, setSelection] = useState<SourceSelection | null>(null);
  const [refused, setRefused] = useState(false);
  const [returnTo, setReturnTo] = useState<QuoteOrigin | null>(null);
  const returnButton = useRef<HTMLButtonElement>(null);
  const [following, setFollowing] = useState<ReadonlyMap<string, string>>(new Map());
  const resolvedFollowing = useRef(new Set<string>());
  const pages = useRef(1);
  // A removal in any of these conversations concerns this fan.
  const chats = useRef<readonly string[]>([conversationId]);
  const scroll = useRef<HTMLDivElement>(null);
  const anchor = useRef<{ label: string; top: number } | null>(null);
  const pending = useRef<AbortController | null>(null);
  const quote = useRef<{ controller: AbortController; origin: QuoteOrigin } | null>(null);
  const expanding = useRef<AbortController | null>(null);
  const previews = useRef<AbortController | null>(null);

  const findings = useStartupState('findings');
  // A removal can take minutes, and the read is refused until it is over.
  const failure = error === 'repeating' && (report || findings === 'starting') ? null : error;
  const waiting = !report && !absent && !failure;
  const known = useResultLayout(report && true, false);
  const { startup, blocked, renewing: returning } = useSavedResults('report', Boolean(report), waiting, 'findings', chats.current);
  const renewing = returning || known && waiting && !blocked;
  const reopenContext = useRef(false);
  const dialog = useRenewedSource(selection && { ...selection, sourceLoading: !selection.source && !selection.sourceError },
    report?.publication.publication_id, (renewing || loading) && !refused, (matches, { expanded }) => {
      const origin = quote.current?.origin;
      if (!origin || !report) return;
      for (const row of subjects) for (const mention of row.mentions) {
        const phrase = matches(mention.reference);
        const reference = phrase ? mention.reference : mention.next.reference;
        if (!reference || !matches(reference)) continue;
        reopenContext.current = Boolean(expanded);
        void openSource(reference, { ...origin, key: quoteKey(mention, phrase ? 'phrase' : 'next') }, phrase ? mention : undefined);
        return;
      }
    }, () => chats.current);
  const { withdraw } = dialog;
  const clearReport = useCallback(() => {
    withdraw();
    pending.current?.abort();
    pending.current = null;
    quote.current?.controller.abort();
    previews.current?.abort();
    resolvedFollowing.current.clear();
    anchor.current = null;
    setReport(null);
    setSubjects([]);
    setFollowing(new Map());
    setSelection(null);
    setAdding(false);
  }, [withdraw]);

  const readAgain = useCallback(() => setAttempt(previous => previous + 1), []);
  const renew = useCallback(() => {
    repeats.reset();
    clearReport();
    setError(null);
    setLoading(true);
    readAgain();
  }, [clearReport, readAgain, repeats]);
  useReportReset(renew, () => chats.current);

  const repeatLater = useCallback((reason: unknown) => repeats.failed(reason, readAgain, () => setError('repeating')), [readAgain, repeats]);

  // Reads all loaded pages, or continues a shown report from its own cursor.
  function read(shown: ConversationSubjectsReport | null = null) {
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    const started = resultVersion('findings');
    setLoading(true);
    setError(last => last === 'final' ? null : last);
    void repeats.run(controller, async () => {
      let page = shown;
      let count = shown ? pages.current - 1 : 0;
      const rows = shown ? [...subjects] : [];
      // The service only looks for removals in the conversations of its own page.
      const covered = new Set(shown ? chats.current : []);
      do {
        page = await client.read({ account, conversationId, rowCursor: page?.row_page.next_cursor,
          normalization: page?.normalization_sha256 }, controller.signal);
        rows.push(...page.row_page.items);
        page.conversations.forEach(id => covered.add(id));
        count++;
      } while (count < pages.current && page.row_page.next_cursor);
      if (new Set(rows.map(row => row.subject_id)).size !== rows.length) throw new Error('The subject page changed.');
      if (expired(page) || resultVersion('findings', [...covered]) > started) throw refusedReport();
      return { page, count, covered, rows: page.availability === 'available' ? rows : [] };
    }).then(({ page, count, covered, rows }) => {
      if (pending.current !== controller) return;
      pending.current = null;
      repeats.reset();
      const node = scroll.current;
      if (node && node.scrollTop > 0) {
        const first = [...node.querySelectorAll<HTMLElement>('[data-subject]')].find(row =>
          row.getBoundingClientRect().bottom > node.getBoundingClientRect().top);
        if (first) anchor.current = { label: first.dataset.subject!, top: first.getBoundingClientRect().top };
      }
      pages.current = count;
      chats.current = [...covered];
      if (page.publication.publication_id !== report?.publication.publication_id) {
        quote.current?.controller.abort();
        setSelection(null);
      }
      setReport(page);
      setSubjects(rows);
      setError(null);
      setAdding(false);
      setLoading(false);
    }, (reason: unknown) => {
      if (pending.current !== controller) return;
      pending.current = null;
      const refusedRead = reason instanceof FindingsClientError && reason.state === 'building';
      if (!repeatLater(reason)) {
        clearReport();
        pages.current = 1;
        setError('final');
        setLoading(false);
        void analyticsStoreActions.refreshFindings();
      } else if (refusedRead) {
        clearReport();
        // The removal can be over before its refusal arrives.
        if (findings === 'starting' && startupReadiness()?.findings === 'ready') readAgain();
      } else if (report) setLoading(false);
    });
  }

  useLayoutEffect(() => {
    if (absent) {
      repeats.reset();
      clearReport();
      pages.current = 1;
      setError(null);
      setLoading(false);
      void analyticsStoreActions.refreshFindings();
      return;
    }
    read();
    return () => pending.current?.abort();
  }, [absent, account, attempt, clearReport, client, conversationId, newest, repeats]);

  useEffect(() => { if (findings === 'ready' && repeats.retrying) readAgain(); }, [findings, readAgain, repeats]);
  useEffect(() => () => {
    repeats.reset();
    quote.current?.controller.abort();
  }, [repeats]);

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
    if (loading) {
      if (canFocus) pane.focus({ preventScroll: true });
      return;
    }
    const target = returnButton.current;
    pane.scrollTop = returnTo.scrollTop;
    if (target) pane.scrollTop += target.getBoundingClientRect().top - pane.getBoundingClientRect().top - returnTo.offset;
    if (canFocus) (target ?? pane).focus({ preventScroll: true });
    setReturnTo(null);
  }, [returnTo, loading]);

  useLayoutEffect(() => {
    const expiry = report?.expires_at;
    if (!expiry) return;
    const deadline = Date.parse(expiry);
    let timer: ReturnType<typeof setTimeout>;
    let active = true;
    function checkExpiry() {
      if (!active) return;
      const remaining = deadline - Date.now();
      if (remaining <= 0) renew();
      else timer = setTimeout(checkExpiry, Math.min(remaining, 2_147_483_647));
    }
    checkExpiry();
    return () => { active = false; clearTimeout(timer); };
  }, [renew, report]);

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
          const key = previewKey(ref);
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
            } else if (sourceRefused(failure)) {
              clearReport();
              setLoading(true);
              repeatLater(refusedReport());
            }
          }
        }
      }
    })();
    return () => controller.abort();
  }, [clearReport, client, repeatLater, subjects]);

  function showMore() {
    if (adding) return;
    pages.current += 1;
    setAdding(true);
    read(report);
  }

  function refuse() {
    setRefused(true);
    renew();
  }

  async function openSource(reference: ReportEvidence, origin: QuoteOrigin, mention?: ConversationSubjectMention, retried = false) {
    if (!report || loading) {
      if (loading) { quote.current = { controller: new AbortController(), origin }; dialog.defer(reference); }
      return;
    }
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
      if (sourceRefused(failure)) refuse();
      else setSelection({ source: null, ...quoteFailure(failure, retried ? undefined : () => { if (!controller.signal.aborted) void openSource(reference, origin, mention, true); }) });
    }
  }

  async function showContext() {
    if (!quote.current) return;
    const { controller } = quote.current;
    const source = selection?.source;
    if (controller.signal.aborted || expanding.current === controller
      || !source || selection.sourceContext || !report || !('report_publication' in source.reference)) return;
    expanding.current = controller;
    setSelection({ source, sourceError: null, contextLoading: true });
    try {
      // An earlier page can have the publication before the last removal of another fan.
      const request = { reference: source.reference, ...reportPin({ publication_id: source.reference.report_publication }), before: 5, after: 5 };
      const sourceContext = await client.context(request, source, controller.signal);
      if (!controller.signal.aborted) setSelection({ source, sourceError: null, sourceContext });
    } catch (failure) {
      if (controller.signal.aborted) return;
      if (sourceRefused(failure)) refuse();
      else {
        setSelection({ source, sourceError: null, ...contextFailure(failure) });
      }
    } finally {
      if (expanding.current === controller) expanding.current = null;
    }
  }

  useEffect(() => {
    if (selection?.source && reopenContext.current) {
      reopenContext.current = false;
      void showContext();
    }
  }, [selection]);

  async function retry() {
    await analyticsStoreActions.refreshFindings();
    if (!absent) renew();
  }

  const start = report?.effective_window.start;
  const status = failure ? 'We couldn’t open this fan’s mentions.' + (failure === 'repeating' ? ' The app keeps trying.' : '')
    : report?.unavailable_reason ? unavailableStatus[report.unavailable_reason]
      : checkingAccess ? 'Checking report access…'
      : absent ? readiness === 'unavailable' ? savedPhraseGroupingUnavailable : 'This fills in once your report is ready.'
        : waiting ? 'Finding mentions…' : '';
  return <FanReportCard>
    {startup && <StartupStatus message={startup} variant="body2" sx={{ gridArea: '1 / 1' }} />}
    <Box ref={scroll} tabIndex={-1} data-reading-viewport aria-busy={loading} data-reserved-region="conversation-subjects-content" data-region-role="scroll"
      sx={{ gridArea: '1 / 1', minHeight: 0, overflowY: 'auto', scrollbarGutter: 'stable', visibility: startup ? 'hidden' : 'visible' }}>
      <WaitingWords renewing={renewing}>Finding mentions…</WaitingWords>
      <Typography role="status" variant="body2">{renewing ? '' : status}</Typography>
      {/* The first two lines stay free for the words. */}
      <ResultSlot empty={renewing} placeholder={<Box sx={{ position: 'sticky', top: 0, pt: '3rem' }}><SubjectShapes /></Box>}>
      {(failure === 'final' || absent && readiness === 'unavailable') &&
        <Button size="small" onClick={() => void retry()}>Try again</Button>}
      {waiting && <SubjectShapes />}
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
            const preview = ref && following.get(previewKey(ref));
            return <Box component="li" key={evidenceKey(mention.reference)} sx={{ minWidth: 0, mb: 1 }}>
              <Button size="small" aria-label={`${mention.literal_key} · ${formatDateLabel(mention.sent_at)} · Quote ${index + 1}`} sx={{ textAlign: 'left', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', maxWidth: '100%' }}
                data-result-key={phraseKey} ref={returnTo?.key === phraseKey ? returnButton : undefined}
                onClick={event => void openSource(mention.reference, quoteOrigin(event.currentTarget, phraseKey), mention)}>
                {mention.literal_key} · {formatDateLabel(mention.sent_at)}
              </Button>
              {ref ? <>
                <Button size="small" aria-label={`Next from you after ${mention.literal_key} · Quote ${index + 1}`}
                  data-result-key={nextKey} ref={returnTo?.key === nextKey ? returnButton : undefined}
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
      {report?.row_page.has_more && <Button disabled={adding} onClick={showMore}>{adding ? 'Loading…' : 'Show more'}</Button>}
      </ResultSlot>
    </Box>
    <MentionEvidenceDialog conversations={chats.current} state={{ ...selection, ...dialog.display,
      sourceError: refused ? messageUnavailable : selection?.sourceError ?? null }}
    actions={{ showContext, closeSource: () => {
      dialog.cancel();
      reopenContext.current = false;
      quote.current?.controller.abort();
      setSelection(null);
      if (refused) setRefused(false);
    } }}
    onExited={() => {
      if (!quote.current || selection || refused) return;
      setReturnTo(quote.current.origin);
      quote.current = null;
    }} />
  </FanReportCard>;
}
