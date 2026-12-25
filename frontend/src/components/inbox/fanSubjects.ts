import { formatMessageDate, formatMessageDateHeading, messageCalendarKey } from './inboxModel';
import type { ConversationSubjectsReport, FanSubject } from '../../analytics/conversationSubjects';
import { subjectKey } from '../../analytics/literalsContract';
import type { ReportEvidence } from '../../analytics/questionContract';
import { fingerprint } from '../../utils/fingerprint';

type Mention = FanSubject['mentions'][number];
type Reading = Pick<ConversationSubjectsReport, 'reading' | 'most_raised' | 'effective_window'>;
/** A saved message, or the phrase that its span names. */
export type WantedWords = { reference: ReportEvidence; phrase?: string };

const monthName = new Intl.DateTimeFormat('en-GB', { month: 'long' });
const dayOf = (value: string) => messageCalendarKey(value)!;
const monthOf = (value: string) => dayOf(value).slice(0, 7);

/** Names a subject in every report without keeping its words. */
export const subjectName = (row: FanSubject) => fingerprint(subjectKey(row.label));

/** Fans write most subjects in lower case. A first word with a spelling of its own keeps it. */
export const subjectTitle = (label: string) => label.replace(/^\p{Ll}(?=[^\p{Lu}\s]*(?:\s|$))/u, letter => letter.toUpperCase());

/** What stands next to the date of a subject. It is only true once all messages of the fan have been read. */
export function subjectFact(row: FanSubject, { reading, most_raised, effective_window: { start } }: Reading, now = new Date()) {
  if (!reading.complete || !start) return null;
  if (row.subject_id === most_raised) return 'Raised most';
  const month = monthOf(row.first_seen);
  return month === monthOf(now.toISOString()) && month > monthOf(start)
    ? 'New in ' + monthName.format(new Date(row.first_seen)) : null;
}

/** The words over a subject that came up today, or none for its date. */
export function todayLabel(row: FanSubject, { reading, effective_window: { start } }: Reading, now = new Date()) {
  const today = dayOf(now.toISOString());
  if (dayOf(row.last_seen) !== today) return null;
  if (dayOf(row.first_seen) !== today) return 'Came up again today';
  return reading.complete && start && dayOf(start) < today ? 'New today' : null;
}

/** The newest words of the fan about a subject. One that came up today shows the last ones from before today, with their day.
 * An unread message can lie in between, so they are only called the last ones once all have been read. */
export function leadWords({ mentions }: Pick<FanSubject, 'mentions'>, complete: boolean, now = new Date()): WantedWords & { introduction: string | null } {
  const today = dayOf(now.toISOString());
  const isToday = ({ sent_at }: Mention) => dayOf(sent_at) === today;
  const [newest] = mentions;
  const last = isToday(newest) && mentions.find(mention => !isToday(mention));
  const { reference, literal_key } = last || newest;
  const day = last && (complete ? formatMessageDateHeading : formatMessageDate)(last.sent_at, now);
  return { reference, phrase: literal_key, introduction: day ? !complete || day === 'Yesterday' ? day : `Last time, on ${day}` : null };
}

/** The messages of an opened subject, each with what came next. */
const openedWords = ({ mentions }: Pick<FanSubject, 'mentions'>) => mentions.flatMap(({ reference, literal_key, next }): WantedWords[] =>
  [{ reference, phrase: literal_key }, ...(next.reference ? [{ reference: next.reference }] : [])]);

/** What the card shows, and the words of the first tile for the way back to the list. */
export const wantedWords = (first: readonly FanSubject[], opened: FanSubject | null, complete: boolean, now: Date) =>
  [...(opened ? openedWords(opened) : []), ...first.map(row => leadWords(row, complete, now))];

/** A subject goes with any of its messages. What came next goes alone. */
export const withoutMessages = (rows: readonly FanSubject[], gone: ReadonlySet<string>) => rows.flatMap((row): FanSubject[] =>
  row.mentions.some(({ reference }) => gone.has(reference.message_ref)) ? [] : [{ ...row, mentions: row.mentions.map(mention =>
    mention.next.reference && gone.has(mention.next.reference.message_ref) ? { ...mention, next: { state: 'unreadable', reference: null } } : mention) }]);

/** Everything on the screen stays where it is and is brought up to date. New items only join below. */
export function keepPlaces<T extends object>(shown: readonly T[], next: readonly T[], name: (item: T) => unknown): T[] {
  const fresh = new Map(next.map(item => [name(item), item]));
  const kept = shown.flatMap(item => fresh.get(name(item)) ?? []);
  if (!kept.length) return [...next];
  return [...kept, ...next.slice(next.indexOf(kept[kept.length - 1]) + 1).filter(item => !kept.includes(item))];
}
