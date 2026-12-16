
import { Box, Button, Paper, Skeleton, Stack, Typography } from '@mui/material';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import {
  createConversationSubjectsClient, type ConversationSubjectMention, type ConversationSubjectsReport,
} from '../../analytics/conversationSubjects';
import type { FindingsPublication } from '../../analytics/findingsPublication';
import { literalKey } from '../../analytics/literalsContract';
import { evidenceKey, expectedAccountRef, type ReportEvidence, type SourceEvidence } from '../../analytics/questionContract';
import { savedPhraseGroupingUnavailable, savedReportReadError } from '../../analytics/recurringMentions';
import { QuestionApiError } from '../../services/questionApi';
import { analyticsStoreActions, type AnalyticsStoreState } from '../../store/analyticsStore';
import { messagePreview } from '../../utils/sanitizeMessageHtml';
import { MentionEvidenceDialog } from '../analytics/MentionEvidenceDialog';
import { BoundedSummary } from '../ui/ReservedRegion';

type Subject = ConversationSubjectsReport['row_page']['items'][number];
type Props = { account: string; conversationId: string; baseline: FindingsPublication | null;
  readiness: AnalyticsStoreState['publicationStatus'] };
type SourceSelection = { source: SourceEvidence | null; error: boolean };
const date = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium' });
const number = new Intl.NumberFormat();
const formatDate = (at: string) => date.format(new Date(at));
const nextStatus = {
  none_yet: 'Nothing from you after this yet',
  not_within: 'Nothing from you in the next 20 messages',
  unreadable: 'The next message from you could not be opened.',
} as const;

const unavailableStatus = {
  participant_unavailable: 'The fan for this conversation could not be identified.',
  no_saved_sources: 'No saved messages are available for this conversation.',
  assessment_incomplete: 'There isn’t enough analysed history to tell what this fan raised.',
  task_not_declared: savedPhraseGroupingUnavailable,
  not_prepared: savedPhraseGroupingUnavailable,
  capacity: savedPhraseGroupingUnavailable,
} as const;

function expired(report: ConversationSubjectsReport) {
  return report.expires_at !== null && Date.parse(report.expires_at) <= Date.now();
}

function sourceRefused(error: unknown) {
  return error instanceof QuestionApiError && error.state !== 'error';
}

export function ConversationSubjectsPane({ account, conversationId, baseline, readiness }: Props) {
  const client = useMemo(() => createConversationSubjectsClient(), []);
  const [report, setReport] = useState<ConversationSubjectsReport | null>(null);
  const [subjects, setSubjects] = useState<Subject[]>([]);
  const [loading, setLoading] = useState(Boolean(baseline));
  const [attempt, setAttempt] = useState(0);
  const [error, setError] = useState(false);
  const [selection, setSelection] = useState<SourceSelection | null>(null);
  const [following, setFollowing] = useState<ReadonlyMap<string, string>>(new Map());
  const resolvedFollowing = useRef(new Set<string>());
  const pending = useRef<AbortController | null>(null);
  const quote = useRef<AbortController | null>(null);
  const previews = useRef<AbortController | null>(null);

  const clearRefusedReport = useCallback(() => {
    pending.current?.abort();
    pending.current = null;
    quote.current?.abort();
    previews.current?.abort();
    resolvedFollowing.current.clear();
    setReport(null);
    setSubjects([]);
    setFollowing(new Map());
    setSelection(null);
    setLoading(false);
    setError(true);
    void analyticsStoreActions.refreshFindings();
  }, []);

  useEffect(() => {
    if (!baseline) {
      void analyticsStoreActions.refreshFindings();
      return;
    }
    const controller = new AbortController();
    pending.current = controller;
    setLoading(true);
    setError(false);
    void (async () => {
      if (await expectedAccountRef(account) !== baseline.account_ref) throw new Error('The account changed.');
      if (controller.signal.aborted) return;
      const page = await client.read({ baseline, conversationId }, controller.signal);
      if (controller.signal.aborted) return;
      if (expired(page)) { clearRefusedReport(); return; }
      setReport(page);
      setSubjects([...page.row_page.items]);
    })().catch(() => {
      if (!controller.signal.aborted) clearRefusedReport();
    }).finally(() => {
      if (pending.current === controller) pending.current = null;
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => {
      pending.current?.abort();
      quote.current?.abort();
    };
  }, [account, attempt, baseline, clearRefusedReport, client, conversationId]);

  useEffect(() => {
    const expiry = report?.expires_at;
    if (!expiry) return;
    const deadline = Date.parse(expiry);
    let timer: ReturnType<typeof setTimeout>;
    function checkExpiry() {
      const remaining = deadline - Date.now();
      if (remaining <= 0) clearRefusedReport();
      else timer = setTimeout(checkExpiry, Math.min(remaining, 2_147_483_647));
    }
    checkExpiry();
    return () => clearTimeout(timer);
  }, [clearRefusedReport, report]);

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
            if (!controller.signal.aborted && sourceRefused(failure)) clearRefusedReport();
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
      setSubjects(previous => [...previous, ...page.row_page.items]);
      setReport(page);
    } catch {
      if (!controller.signal.aborted) clearRefusedReport();
    } finally {
      if (pending.current === controller) pending.current = null;
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  async function openSource(reference: ReportEvidence, mention?: ConversationSubjectMention) {
    quote.current?.abort();
    const controller = new AbortController();
    quote.current = controller;
    setSelection({ source: null, error: false });
    try {
      const source = await client.evidence(reference, controller.signal);
      const span = source.browser_span;
      if (mention ? source.direction !== 'inbound' || !span
        || literalKey(source.text.slice(span.start, span.end)) !== mention.literal_key : source.direction !== 'outbound') {
        throw new Error('The saved message changed.');
      }
      if (!controller.signal.aborted) setSelection({ source, error: false });
    } catch (failure) {
      if (controller.signal.aborted) return;
      if (sourceRefused(failure)) clearRefusedReport();
      else setSelection({ source: null, error: true });
    }
  }

  async function retry() {
    await analyticsStoreActions.refreshFindings();
    if (baseline) setAttempt(previous => previous + 1);
  }

  const start = report?.effective_window.start;
  const status = error ? savedReportReadError
    : report?.unavailable_reason ? unavailableStatus[report.unavailable_reason]
      : !baseline ? readiness === 'unavailable' ? savedPhraseGroupingUnavailable : 'Waiting for a saved report for this account.'
        : loading ? 'Checking saved findings…' : '';
  return <Paper component="section" aria-label="What this fan raised" elevation={0} sx={{ p: 2, minWidth: 0 }}>
    <Stack spacing={1}>
      <Typography component="h2" variant="h6">What this fan raised</Typography>
      <Stack direction="row" spacing={1} sx={{ alignItems: 'center', height: '2rem' }}>
        <Typography role="status" variant="body2" noWrap title={status} sx={{ flex: 1, minWidth: 0 }}>{status}</Typography>
        {(error || !baseline) && <Button size="small" sx={{ flexShrink: 0 }} onClick={() => void retry()}>Check for updates</Button>}
      </Stack>
      <Box data-reserved-region="conversation-subjects-content" data-region-role="scroll"
        sx={{ height: '18rem', overflowY: 'auto', scrollbarGutter: 'stable' }}>
        {loading && !report && <Stack spacing={2} aria-hidden="true">
          {[0, 1, 2].map(row => <Stack key={row} spacing={0.5}>
            <Skeleton variant="text" width="70%" height={24} />
            <Skeleton variant="text" width="55%" height={20} />
            <Skeleton variant="rounded" height={56} />
          </Stack>)}
        </Stack>}
        {subjects.map(row => <Stack key={row.subject_id} spacing={0.5} sx={{ mb: 1 }}>
          <Typography component="h3" variant="subtitle1" sx={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{row.label}</Typography>
          <Typography variant="body2" color="text.secondary">
            {number.format(row.occurrences)} {row.occurrences === 1 ? 'time' : 'times'} · last {formatDate(row.last_seen)}
          </Typography>
          <Box component="ul" sx={{ listStyle: 'none', p: 0, m: 0 }}>
            {row.mentions.map(mention => {
              const { state, reference: ref } = mention.next;
              const preview = ref ? following.get(evidenceKey(ref)) : undefined;
              return <Box component="li" key={evidenceKey(mention.reference)} sx={{ minWidth: 0, mb: 1 }}>
                <Button size="small" sx={{ textAlign: 'left', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', maxWidth: '100%' }}
                  onClick={() => void openSource(mention.reference, mention)}>
                  {mention.literal_key} · {formatDate(mention.sent_at)}
                </Button>
                {ref ? <>
                  <Button size="small" onClick={() => void openSource(ref)}>Next from you</Button>
                  <Typography variant="body2" noWrap sx={{ height: '1.25rem', px: 0.5 }}>
                    {preview && <BoundedSummary text={preview} maximum={80} />}
                  </Typography>
                </> : <Typography variant="body2" sx={{ px: 0.5 }}>{nextStatus[state]}</Typography>}
              </Box>;
            })}
          </Box>
        </Stack>)}
        {report?.availability === 'available' && start && (
          subjects.length === 0 ? <Typography variant="body2">Nothing raised since {formatDate(start)}</Typography>
            : <Typography variant="body2" color="text.secondary">Covers messages since {formatDate(start)}</Typography>
        )}
        {report?.row_page.has_more && <Button disabled={loading} onClick={() => void showMore()}>Show more</Button>}
      </Box>
    </Stack>
    <MentionEvidenceDialog state={{ source: selection?.source ?? null,
      sourceLoading: Boolean(selection && !selection.source && !selection.error),
      sourceError: selection?.error ? 'This saved quote could not be verified. Check the report for updates.' : null }}
    actions={{ closeSource: () => { quote.current?.abort(); setSelection(null); } }} />
  </Paper>;
}
