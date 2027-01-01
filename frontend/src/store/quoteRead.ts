import { ResultRead } from './resultRead';
import type { EvidenceContext } from '../analytics/questionContract';
import type { Failure } from '../services/startupCopy';
import type { ReadSignal, Store } from '../services/startupReadiness';

/** A quote belongs to its selection. Closing or changing that selection also ends the wait between attempts. */
export function quoteRead(store: Store, selection: AbortSignal, load: (signal: ReadSignal) => Promise<EvidenceContext>,
  show: (source: EvidenceContext | null, failure: Failure | null) => void) {
  const read = new ResultRead(store);
  const stop = () => read.reset();
  selection.addEventListener('abort', stop, { once: true });
  async function attempt() {
    if (selection.aborted) return;
    const controller = new AbortController();
    const cancel = () => controller.abort();
    selection.addEventListener('abort', cancel, { once: true });
    try {
      const source = await read.run(controller, load);
      if (selection.aborted) return;
      read.reset();
      show(source, null);
    } catch (error) {
      if (selection.aborted) return;
      // A refused verification must withdraw the old quote before the quiet interval ends.
      show(null, null);
      read.failed(error, attempt, failure => show(null, { missing: 'message', ...failure }));
    } finally {
      selection.removeEventListener('abort', cancel);
      if (!read.retrying) selection.removeEventListener('abort', stop);
    }
  }
  return attempt();
}
