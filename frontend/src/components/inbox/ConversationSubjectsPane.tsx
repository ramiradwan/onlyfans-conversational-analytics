import { Box } from '@mui/material';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';

import { FanCard, FanNote, MoreButton, OpenedSubject, ReadingFoot, SubjectList, SubjectMessages } from './FanCard';
import { inOrder, isExact, keepFirst, keepPlaces, nextDay, subjectName, wantedWords, withoutMessages } from './fanSubjects';
import { useSavedWords, type SavedWords } from './useSavedWords';
import {
  createConversationSubjectsClient, refusedReport, type ConversationSubjectsPage, type ConversationSubjectsReport, type FanSubject,
} from '../../analytics/conversationSubjects';
import { FindingsClientError } from '../../analytics/findingsClient';
import type { FindingsPublication } from '../../analytics/findingsPublication';
import { useReportReset, useResultLayout, useRetrying, useSavedResults, useStartupState } from '../../hooks/useStartupMessage';
import { keepsTrying, quitAndOpen } from '../../services/startupCopy';
import { readiness as startupReadiness, resultVersion } from '../../services/startupReadiness';
import { analyticsStoreActions, type AnalyticsStoreState } from '../../store/analyticsStore';
import { ResultRead } from '../../store/resultRead';
import { bridgeTransportStore } from '../../store/transportStore';
import { ResultSlot } from '../ui/ResultSlot';
import { MessageShapes, SubjectShapes } from '../ui/Skeletons';
import { WaitingWords } from '../ui/StartupStatus';

type Props = { account: string; conversationId: string; fan: string; baseline: FindingsPublication | null;
  readiness: AnalyticsStoreState['publicationStatus']; close: ReactNode;
  opened: string | null; onOpen: (subject: string | null) => void; onShowInChat: (words: SavedWords) => void };

const unavailableReason = {
  participant_unavailable: 'The fan in this conversation couldn’t be identified.',
  no_saved_sources: 'No messages are saved for this conversation.',
  assessment_incomplete: 'Some of this fan’s messages haven’t been checked.',
  task_not_declared: 'It isn’t available for this account.',
  not_prepared: 'It hasn’t been worked out for this account yet.',
  capacity: 'There wasn’t enough space to save the subjects.',
} as const;

function expired(report: ConversationSubjectsReport) {
  return report.expires_at !== null && Date.parse(report.expires_at) <= Date.now();
}

const places = (list: HTMLElement) => [...list.querySelectorAll<HTMLElement>('[data-subject], [data-mention]')];
const placeName = ({ dataset }: HTMLElement) => dataset.subject ?? dataset.mention!;

export function ConversationSubjectsPane({ account, conversationId, fan, baseline, readiness, close, opened, onOpen, onShowInChat }: Props) {
  const client = useMemo(() => createConversationSubjectsClient(), []);
  const [repeats] = useState(() => new ResultRead('fan'));
  // Before the first report of the account there is nothing to read, and a new one is announced. A removal only renews it.
  const absent = !baseline && readiness !== 'renewing';
  const unprepared = absent && readiness === 'unavailable';
  const newest = useResultLayout(baseline?.publication_id ?? null, '');
  const [report, setReport] = useState<ConversationSubjectsReport | null>(null);
  // The day that the list is drawn for. It changes with the report, so the first tile keeps the message whose words were read.
  const [now, setNow] = useState(() => new Date());
  const [subjects, setSubjects] = useState<readonly FanSubject[]>([]);
  // The newest order. The shown one waits while the creator is in the list.
  const latest = useRef<readonly FanSubject[]>([]);
  const [total, setTotal] = useState<number | null>(null);
  const [nothing, setNothing] = useState(false);
  const [loading, setLoading] = useState(!absent);
  const [adding, setAdding] = useState(false);
  // The subject whose messages have been read since it was opened. The list already has the words of one of them.
  const [ready, setReady] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [error, setError] = useState<'repeating' | 'final' | null>(null);
  const pages = useRef(1);
  const earlier = useRef(false);
  // A removal in any of these conversations concerns this fan.
  const chats = useRef<readonly string[]>([conversationId]);
  const scroll = useRef<HTMLDivElement>(null);
  const anchor = useRef<{ place: string; top: number } | null>(null);
  const pending = useRef<AbortController | null>(null);
  const pointer = useRef(false);
  const back = useRef<HTMLButtonElement>(null);
  const listTop = useRef<number | null>(null);
  const openedNow = useRef(opened);

  const findings = useStartupState('findings');
  const closed = useStartupState('fan') === 'unavailable';
  const retrying = useRetrying();
  // A removal can take minutes, and the read is refused until it is over.
  const failure = error === 'repeating' && (report || findings === 'starting') ? null : error;
  const waiting = !report && !absent && !failure;
  const known = useResultLayout(report && true, false);
  const { blocked, renewing: returning } = useSavedResults('report', Boolean(report), waiting, 'findings', chats.current);
  const renewing = returning || known && waiting && !blocked;

  const { load, clear, attempt: wordsAttempt, wordsOf } = useSavedWords(client.evidence, refused);
  const clearReport = useCallback(() => {
    pending.current?.abort();
    pending.current = null;
    anchor.current = null;
    latest.current = [];
    clear();
    setReport(null);
    setSubjects([]);
    setTotal(null);
    setNothing(false);
    setAdding(false);
  }, [clear]);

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
  function refused() {
    clearReport();
    setLoading(true);
    repeatLater(refusedReport());
  }

  const inside = () => pointer.current || Boolean(scroll.current?.querySelector(':focus-visible'));
  const find = (rows: readonly FanSubject[]) => rows.findIndex(row => subjectName(row) === openedNow.current);

  // Reads all loaded pages, or continues a shown report from its own cursor. The repeat after a missing message has fresh references,
  // and what still misses its message then leaves the card.
  function read(shown: ConversationSubjectsReport | null = null, repeat = false) {
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    const started = resultVersion('findings');
    const oldest = latest.current[find(latest.current)]?.mentions.at(-1);
    setLoading(true);
    void repeats.run(controller, async () => {
      // The service only looks for removals in the conversations of its own page.
      const covered = new Set(shown ? chats.current : []);
      const next = async (position: { rowCursor?: string | null; subjectId?: number }) => {
        const part = await client.read({ account, conversationId, ...position, normalization: last?.normalization_sha256 }, controller.signal);
        part.conversations.forEach(id => covered.add(id));
        return part;
      };
      // New subjects can move the shown ones to a later page.
      const names = new Set([...latest.current.map(subjectName), openedNow.current]);
      const absent = new Set(shown ? [] : names);
      absent.delete(null);
      const parts: ConversationSubjectsPage[] = [];
      const before = shown ? pages.current - Number(!earlier.current) : 0;
      let last: ConversationSubjectsPage | null = shown;
      while (!last || last.row_page.next_cursor && (before + parts.length < pages.current || absent.size)) {
        last = await next({ rowCursor: last?.row_page.next_cursor });
        last.row_page.items.forEach(row => absent.delete(subjectName(row)));
        parts.push(last);
      }
      // Of a page that is only read for them, the rows below the last one wait for "Show more".
      const items = (some: typeof parts) => some.flatMap(part => part.row_page.items);
      const found = items(parts);
      const end = Math.max(items(parts.slice(0, pages.current - before)).length, 1 + found.findLastIndex(row => names.has(subjectName(row))));
      const whole = parts.filter((_, at) => items(parts.slice(0, at + 1)).length <= end);
      const page = { ...whole.at(-1) ?? shown!, reading: (shown ?? parts[0]).reading! };
      const rows = shown ? [...latest.current] : [];
      const known = new Set(rows.map(row => row.subject_id));
      rows.push(...found.slice(0, end).filter(row => !known.has(row.subject_id)));
      const index = find(rows);
      const kept = (row: FanSubject) => !oldest || row.mentions.some(mention => mention.reference.message_ref === oldest.reference.message_ref)
        || Date.parse(row.mentions.at(-1)!.sent_at) < Date.parse(oldest.sent_at);
      for (let row = rows[index], more = earlier.current; row?.earlier && (more || !kept(row)); more = false) {
        const { row_page: { items: [part] } } = await next({ subjectId: row.subject_id, rowCursor: row.earlier });
        rows[index] = row = { ...row, mentions: [...row.mentions, ...part.mentions], earlier: part.earlier };
      }
      if (new Set(rows.map(row => row.subject_id)).size !== rows.length
        || index >= 0 && new Set(rows[index].mentions.map(mention => mention.reference.message_ref)).size !== rows[index].mentions.length) {
        throw new Error('The subject page changed.');
      }
      const now = new Date();
      return { page, count: before + whole.length, covered, rows: inOrder(rows, now), now };
    }).then(async result => {
      const { page, covered, now } = result;
      // The list appears with its words, or without them when their read failed. The shown list can ask in between.
      while (!controller.signal.aborted) {
        const { rows } = result;
        const first = [rows, ...(openedNow.current === null && inside() ? [keepPlaces(subjects, rows, subjectName)] : [])].flatMap(list => list.slice(0, 1));
        const missing = await load(wantedWords(first, rows[find(rows)] ?? null, now));
        if (missing?.size) {
          if (!repeat) {
            if (pending.current === controller) read(null, true);
            break;
          }
          result.rows = inOrder(withoutMessages(rows, missing), now);
          void analyticsStoreActions.refreshFindings();
        } else if (missing || openedNow.current !== null) break;
      }
      if (expired(page) || resultVersion('findings', [...covered]) > started) throw refusedReport();
      return result;
    }).then(({ page, count, covered, rows, now }) => {
      if (pending.current !== controller) return;
      pending.current = null;
      repeats.reset();
      const node = scroll.current;
      if (node && (node.scrollTop > 0 || openedNow.current && inside())) {
        const first = places(node).find(row => row.getBoundingClientRect().bottom > node.getBoundingClientRect().top);
        if (first) anchor.current = { place: placeName(first), top: first.getBoundingClientRect().top };
      }
      const { unread, messages } = page.reading;
      const held = !openedNow.current && inside();
      pages.current = count;
      earlier.current = false;
      chats.current = [...covered];
      latest.current = rows;
      setReport(page);
      setNow(now);
      setSubjects(last => held ? keepFirst(last, keepPlaces(last, rows, subjectName), now) : rows);
      setTotal(last => messages ?? (unread ? last : null));
      setNothing(last => page.availability === 'available' ? !rows.length && page.reading.complete : last && unread > 0 && !messages);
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
        earlier.current = false;
        setError('final');
        setLoading(false);
        void analyticsStoreActions.refreshFindings();
      } else if (refusedRead || repeat) {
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
  useEffect(() => () => repeats.reset(), [repeats]);
  useEffect(() => {
    if (failure !== 'final') return;
    // Only another report or another connection can answer now. A new report starts its own read.
    let { session } = bridgeTransportStore.getState();
    return bridgeTransportStore.subscribe(() => {
      const next = bridgeTransportStore.getState().session;
      if (!next || next === session) return;
      session = next;
      readAgain();
    });
  }, [failure, readAgain]);

  useLayoutEffect(() => {
    const node = scroll.current;
    const saved = anchor.current;
    anchor.current = null;
    if (!node || !saved) return;
    const row = places(node).find(item => placeName(item) === saved.place);
    if (row) node.scrollTop += row.getBoundingClientRect().top - saved.top;
  }, [subjects]);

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

  const index = subjects.findIndex(row => subjectName(row) === opened);
  const subject = index < 0 ? null : subjects[index];
  useEffect(() => {
    if (report) void load(wantedWords(subjects.slice(0, 1), subject, now)).then(missing => {
      if (missing?.size) {
        if (!pending.current) read(null, true);
      } else if (missing) setReady(opened);
    });
  }, [findings, load, now, opened, report, subject, subjects, wordsAttempt]);
  // Without its messages, an opened subject leaves the list.
  useLayoutEffect(() => {
    if (opened === null || !report || subject || loading) return;
    // The focus only follows when it was in the card.
    const focused = document.activeElement;
    if (focused !== document.body && !scroll.current?.contains(focused)) listTop.current = null;
    onOpen(null);
  }, [loading, onOpen, opened, report, subject]);

  // The focus and the place in the list come back with it.
  useLayoutEffect(() => {
    const last = openedNow.current;
    openedNow.current = opened;
    const node = scroll.current;
    if (!node || listTop.current === null) return;
    if (opened !== null) {
      node.scrollTop = 0;
      back.current?.focus({ preventScroll: true });
      return;
    }
    node.scrollTop = listTop.current;
    listTop.current = null;
    (places(node).find(item => placeName(item) === last)?.querySelector('button') ?? node).focus({ preventScroll: true });
  }, [opened]);

  const settle = () => setSubjects(latest.current);
  function open(name: string) {
    listTop.current = scroll.current?.scrollTop ?? 0;
    setSubjects(last => keepPlaces(last, latest.current, subjectName));
    onOpen(name);
  }
  function showList() {
    listTop.current ??= 0;
    settle();
    onOpen(null);
  }
  function more(messages: boolean) {
    if (adding) return;
    if (messages) earlier.current = true;
    else pages.current += 1;
    setAdding(true);
    read(report);
  }

  const reading = total !== null && report ? { read: total - report.reading.unread, total } : null;
  const atLeast = report !== null && !isExact(report.reading, total);
  const trouble = closed || failure !== null;
  const advice = closed && !retrying ? quitAndOpen : (closed || failure === 'repeating') && keepsTrying;
  const unfinished = report?.unavailable_reason === 'assessment_incomplete' && report.reading.unread > 0;
  const paused = report !== null && report.reading.paused && report.reading.unread > 0;
  const shapes = !trouble && !subjects.length && !nothing && !unprepared && !paused && (!report?.unavailable_reason || unfinished);
  const messages = subject && { ...subject, mentions: subject.mentions.filter(({ reference }) => ready === opened && wordsOf(reference)) };
  // An opened subject also takes the place of the title, so its area is a new one and not the moved list.
  return <FanCard close={close} title={opened === null || trouble} tile={messages && !renewing ? index : undefined}>
    <Box key={String(opened === null)} ref={scroll} tabIndex={-1} data-reading-viewport aria-busy={loading} data-reserved-region="conversation-subjects-content" data-region-role="scroll"
      onPointerEnter={() => { pointer.current = true; }} onPointerLeave={() => { pointer.current = false; if (!inside()) settle(); }}
      onBlur={event => { if (!pointer.current && !event.currentTarget.contains(event.relatedTarget)) settle(); }}
      sx={{ flex: 1, minHeight: 0, overflowY: 'auto', scrollbarGutter: 'stable', pl: 1.25, pt: messages ? 0 : 1.25, '&:focus-visible': { outline: 'none' },
        // The scroll bar is the space on the right. Where it takes no room, the content keeps that space itself.
        '& > [data-result-slot]': { width: 'min(100%, 100cqi - 20px)' } }}>
      <WaitingWords renewing={renewing || shapes && !reading} sx={{ px: '18px', transform: 'translateY(14px)' }}>Finding subjects…</WaitingWords>
      <ResultSlot empty={renewing} placeholder={<Box sx={{ position: 'sticky', top: 0, pt: messages ? 1.25 : 0 }}><SubjectShapes /></Box>}>
        <Box role="status">
          {trouble ? <FanNote>{advice}</FanNote>
            : nothing ? <FanNote quiet title="Nothing raised yet">Subjects show up here as this fan raises them.</FanNote>
              : unprepared ? <FanNote title="Nothing to show yet">What this fan raises shows up here once the app has checked their messages.</FanNote>
                : paused && !subjects.length ? <FanNote title="Reading was paused">To continue, go to Settings.</FanNote>
                  : report?.unavailable_reason && !shapes && <FanNote>{unavailableReason[report.unavailable_reason]}</FanNote>}
        </Box>
        {shapes && <SubjectShapes />}
        {messages ? <>
          <OpenedSubject row={messages} index={index} atLeast={atLeast} back={back} onBack={showList} />
          <Box sx={{ p: '8px 0 16px', '& > ul + button': { mt: 1.25 } }}>
            {messages.mentions.length ? <SubjectMessages mentions={messages.mentions} wordsOf={wordsOf} onShow={onShowInChat} /> : <MessageShapes nextDays={subject.mentions.map(nextDay)} />}
            {messages.earlier && messages.mentions.length > 0 && <MoreButton loading={adding} onClick={() => more(true)}>Show earlier messages</MoreButton>}
          </Box>
        </> : report && subjects.length > 0 && <>
          <SubjectList rows={subjects} report={report} now={now} atLeast={atLeast} fan={fan} wordsOf={wordsOf} onOpen={open} />
          {report.row_page.has_more && <MoreButton loading={adding} onClick={() => more(false)}>Show more</MoreButton>}
        </>}
      </ResultSlot>
    </Box>
    {reading && <ReadingFoot {...reading} paused={paused} found={subjects.length > 0} />}
  </FanCard>;
}
