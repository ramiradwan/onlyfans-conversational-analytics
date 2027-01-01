import { useCallback, useEffect, useRef, useState } from 'react';

import type { WantedWords } from './fanSubjects';
import { literalKey } from '../../analytics/literalsContract';
import type { ReportEvidence, EvidenceContext } from '../../analytics/questionContract';
import { useReportExpiry } from '../../hooks/useReportExpiry';
import { QuestionApiError } from '../../services/questionApi';
import { recoveryOf, ResultRead } from '../../store/resultRead';
import type { ReadFailure } from '../../utils/failure';

export type SavedWords = Pick<EvidenceContext['items'][number], 'text' | 'browser_span'> & Pick<EvidenceContext, 'location'>;
type Read = (reference: ReportEvidence, signal: AbortSignal) => Promise<EvidenceContext>;

/** The same version of a message has the same words in every report. */
const wordsKey = ({ message_ref, source_version_digest, span }: ReportEvidence) =>
  JSON.stringify([message_ref, source_version_digest, span?.start, span?.end]);

const sameWords = ({ text, direction, browser_span }: EvidenceContext['items'][number], phrase?: string) => phrase === undefined ? direction === 'outbound'
  : direction === 'inbound' && browser_span && literalKey(text.slice(browser_span.start, browser_span.end)) === phrase;

/** Reads the words behind references, one message at a time. */
export function useSavedWords(evidence: Read, refused: (reason?: unknown) => void) {
  const [words, setWords] = useState<ReadonlyMap<string, SavedWords>>(new Map());
  const [expiry, setExpiry] = useState<string | null>(null);
  useReportExpiry(expiry, () => refused());
  const [repeats] = useState(() => new ResultRead('fan'));
  const [attempt, setAttempt] = useState(0);
  /** Why words are missing, for the words that were asked for last. */
  const [failure, setFailure] = useState<{ key: string; failure: ReadFailure } | null>(null);
  const saved = useRef(new Map<string, SavedWords>());
  const running = useRef<{ key: string; controller: AbortController; done: Promise<ReadonlySet<string> | null> } | null>(null);
  const latest = useRef(refused);
  useEffect(() => { latest.current = refused; });

  const read = useCallback(async (asked: string, wanted: readonly WantedWords[], signal: AbortSignal) => {
    const missing = new Set<string>();
    for (const { reference, phrase } of wanted) {
      const key = wordsKey(reference);
      if (saved.current.has(key)) continue;
      try {
        const controller = new AbortController();
        const abort = () => controller.abort();
        signal.addEventListener('abort', abort);
        const { items: [source], location, expires_at } = await repeats.run(controller, attempt => evidence(reference, attempt))
          .finally(() => signal.removeEventListener('abort', abort));
        if (signal.aborted) return null;
        if (Date.parse(expires_at) <= Date.now()) { latest.current(); return null; }
        setExpiry(last => !last || Date.parse(expires_at) < Date.parse(last) ? expires_at : last);
        if (sameWords(source, phrase)) saved.current.set(key, { text: source.text, location, browser_span: source.browser_span });
        else missing.add(reference.message_ref);
        repeats.reset();
        setFailure(null);
      } catch (error) {
        if (signal.aborted) return null;
        const recovery = recoveryOf(error);
        if (error instanceof QuestionApiError && error.missingEvidence) missing.add(reference.message_ref);
        else if (error instanceof QuestionApiError && error.invalidatesReport) {
          latest.current();
          return null;
        } else if (recovery === 'none') {
          latest.current(error);
          return null;
        } else {
          repeats.failed(error, () => setAttempt(last => last + 1), failure => setFailure({ key: asked, failure }));
          break;
        }
      }
    }
    setWords(last => last.size === saved.current.size ? last : new Map(saved.current));
    return missing;
  }, [evidence, repeats]);

  /** Answers with the messages that are missing. The last call names everything that is wanted and replaces an earlier one, which then has no answer. */
  const load = useCallback((wanted: readonly WantedWords[]) => {
    const key = wanted.map(({ reference }) => wordsKey(reference)).join();
    if (running.current?.key === key) return running.current.done;
    running.current?.controller.abort();
    setFailure(last => last?.key === key ? last : null);
    const controller = new AbortController();
    const done = read(key, wanted, controller.signal).finally(() => {
      if (running.current?.controller === controller) running.current = null;
    });
    running.current = { key, controller, done };
    return done;
  }, [read]);

  const stop = useCallback(() => {
    running.current?.controller.abort();
    running.current = null;
    repeats.reset();
  }, [repeats]);
  const clear = useCallback(() => {
    stop();
    saved.current.clear();
    setExpiry(null);
    setFailure(null);
    setWords(new Map());
  }, [stop]);
  useEffect(() => stop, [stop]);

  return { load, clear, attempt, failure: failure?.failure ?? null, wordsOf: (reference: ReportEvidence) => words.get(wordsKey(reference)) };
}
