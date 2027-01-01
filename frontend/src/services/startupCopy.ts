import { protocolRecovery } from '../../shared-setup/recovery.js';
import type { ReadFailure, Recovery } from '../utils/failure';

export const quitAndOpen = 'Quit the app from its icon next to the clock, then open it again.';
export const appError = 'The app ran into an error.';
const notReady = 'The app wasn’t ready.';
const messages = { part: 'Messages', failed: 'Messages couldn’t load.', update: 'Messages couldn’t update.' };
const noAnalytics = 'Analytics aren’t available for this account.';
const progress = 'Report progress couldn’t load.';
const noReport = 'Your report isn’t available for this account.';
const noSubjects = 'Subjects aren’t available for this account.';

const words = <Place extends string>(all: Record<Place, { part: string; failed: string; update?: string; refused?: string }>) => all;
const places = words({
  connections: { part: 'Browser extension', failed: appError },
  history: { part: 'Inbox', failed: 'Message history settings couldn’t load.', refused: 'Message history settings aren’t available for this account.' },
  analysisSettings: { part: 'Analytics', failed: 'Analysis settings couldn’t load.', refused: noAnalytics },
  progress: { part: 'Your report', failed: progress, refused: progress },
  inbox: { part: 'Inbox', failed: 'Your inbox couldn’t load.' },
  conversations: { part: 'Conversations', failed: 'Conversations couldn’t load.', update: 'Conversations couldn’t update.', refused: 'Conversations aren’t available for this account.' },
  dashboard: { part: 'Your numbers', failed: 'Your numbers couldn’t load.', update: 'Your numbers couldn’t update.', refused: 'Your numbers aren’t available for this account.' },
  analytics: { part: 'Analytics', failed: 'Analytics couldn’t load.', update: 'Analytics couldn’t update.', refused: noAnalytics },
  topics: { part: 'Topics', failed: 'Topics couldn’t load.', update: 'Topics couldn’t update.', refused: 'Topics aren’t available for this account.' },
  topicMessages: { ...messages, refused: 'These messages are no longer available.' },
  phrases: { part: 'Phrases', failed: 'Phrases couldn’t load.', update: 'Phrases couldn’t update.', refused: 'Phrases aren’t available for this account.' },
  questions: { part: 'Questions', failed: 'Questions couldn’t load.', refused: 'Questions aren’t available for this account.' },
  answer: { part: 'Answer', failed: 'The answer couldn’t load.', refused: 'We couldn’t answer this question.' },
  report: { part: 'Your report', failed: 'Your report couldn’t load.', update: 'Your report couldn’t update.', refused: noReport },
  messages: { ...messages, refused: 'This conversation is no longer available.' },
  earlierMessages: { part: 'Earlier messages', failed: 'Earlier messages couldn’t load.', refused: 'Earlier messages are no longer available.' },
  message: { part: 'Message', failed: 'This message couldn’t load.', refused: 'This message is no longer available.' },
  subjects: { part: 'Subjects', failed: 'Subjects couldn’t load.', update: 'Subjects couldn’t update.', refused: noSubjects },
  moreSubjects: { part: 'More subjects', failed: 'More subjects couldn’t load.', refused: noSubjects },
});

/** Something that a page can't show, and what follows. It has the rest when a read of the page failed. */
export interface Failure extends Partial<ReadFailure> {
  missing: keyof typeof places;
  recovery: Recovery;
}
export const partName = (missing: Failure['missing']) => places[missing].part;

export function readTitle(missing: Failure['missing'], retained = false) {
  const place = places[missing];
  return retained && place.update ? place.update : place.failed;
}

export const readLabel = (missing: Failure['missing'], retained = false) => readTitle(missing, retained).slice(0, -1);

export function failureWords({ missing, recovery }: Failure, retained = false) {
  const refused = recovery === 'none' && places[missing].refused;
  return { title: refused || readTitle(missing, retained), body: recovery === 'restart' ? quitAndOpen : null };
}

const causes = {
  no_connection: 'The app isn’t answering.',
  app_starting: notReady,
  app_busy: notReady,
  no_answer: 'Loading took too long.',
  app_error: appError,
  answer_unreadable: appError,
};
/** Why something is missing, and the code for it. Every code comes from this list, except for the number of an HTTP status. */
export function causeOf(answer: string | null | undefined): { code: string; cause: string } {
  const named = (code: keyof typeof causes) => ({ code, cause: causes[code] });
  if (answer === 'no_connection') return named(answer);
  if (answer === null) return named('no_answer');
  if (answer === 'unreadable') return named('answer_unreadable');
  if (answer === 'starting' || answer?.endsWith('_building')) return named('app_starting');
  if (answer && /^(429|503)$|_(unavailable|backpressure|cancelled|closed|changed)$/.test(answer)) return named('app_busy');
  if (answer && (Object.hasOwn(protocolRecovery, answer) || answer === 'projection_failed' || answer === 'projection_damaged')) {
    return { code: answer, cause: causes.app_error };
  }
  const status = answer && /^\d{3}$/.test(answer);
  return { code: !answer ? 'app_error' : status ? `app_error_${answer}` : 'unknown', cause: causes.app_error };
}

/** What stands in the place of results while they can't be read: a line while the app starts, or why it didn't. */
export type Startup = string | Failure;
export const asFailure = (startup: Startup | null) => typeof startup === 'string' ? null : startup;
export function startupText(startup: Startup) {
  if (typeof startup === 'string') return startup;
  const { title, body } = failureWords(startup);
  return body ? `${title} ${body}` : title;
}

const startingAnalytics = 'Getting your analytics ready…';
const startingInbox = 'Opening your inbox…';
export const startingLine = {
  inbox: startingInbox, conversations: startingInbox, dashboard: startingInbox,
  analytics: startingAnalytics, topics: startingAnalytics, questions: startingAnalytics, report: 'Getting your report ready…',
};
export const closedInbox: Failure = { missing: 'inbox', recovery: 'restart' };

// The words for the startup work that the service names. A step without words keeps the line above.
const steps: Record<string, string> = {
  messages_check: 'Checking your messages…',
  inbox_check: 'Checking your inbox…',
  analytics_check: 'Checking your analytics…',
  inbox_update: 'Updating your inbox…',
};
export const stepCopy = (step: string | undefined) => step !== undefined && Object.hasOwn(steps, step) ? steps[step] : null;
