import { formatMessageDateHeading, messageCalendarKey } from './inboxModel';
import type { ConversationSubjectsReport, FanSubject } from '../../analytics/conversationSubjects';
import { subjectKey } from '../../analytics/literalsContract';
import type { ReportEvidence } from '../../analytics/questionContract';
import { fingerprint } from '../../utils/fingerprint';

type Mention = FanSubject['mentions'][number];
type Reading = Pick<ConversationSubjectsReport, 'reading' | 'effective_window'>;
/** A saved message, or the phrase that its span names. */
export type WantedWords = { reference: ReportEvidence; phrase?: string };

const dayOf = (value: string) => messageCalendarKey(value)!;

/** The day of the message that came next. None when no such message is known. */
export const nextDay = ({ reference, next }: Mention) => !next.reference ? 'none' : dayOf(next.reference.sent_at) === dayOf(reference.sent_at) ? 'same' : 'other';

/** Names a subject in every report without keeping its words. */
export const subjectName = (row: FanSubject) => fingerprint(subjectKey(row.label));

/** Fans write most subjects in lower case. A first word with a spelling of its own keeps it. */
export const subjectTitle = (label: string) => label.replace(/^\p{Ll}(?=[^\p{Lu}\s]*(?:\s|$))/u, letter => letter.toUpperCase());

/** The day of a message, for the middle of a line. */
export function dayInLine(value: string, now?: Date) {
  const day = formatMessageDateHeading(value, now);
  return day === 'Today' || day === 'Yesterday' ? day.toLowerCase() : day;
}

/** The words over a subject that came up today. It is only new once all messages of the fan have been read. */
export function todayLabel(row: FanSubject, { reading, effective_window: { start } }: Reading, now: Date) {
  const today = dayOf(now.toISOString());
  if (dayOf(row.last_seen) !== today) return null;
  if (dayOf(row.first_seen) !== today) return 'Came up again today';
  return reading.complete && start && dayOf(start) < today ? 'New today' : 'Today';
}

/** Of a subject that came up today, the last message from before today. */
function beforeToday({ mentions }: FanSubject, now: Date) {
  const today = dayOf(now.toISOString());
  return dayOf(mentions[0].sent_at) === today ? mentions.find(({ sent_at }) => dayOf(sent_at) !== today) : undefined;
}

/** The message that the first tile shows with what came next. */
export const leadMention = (row: FanSubject, now: Date): Mention => beforeToday(row, now) ?? row.mentions[0];

/** Whether no unread message can add to the numbers. A few new ones are left out, because they are read in a moment and all numbers would flash.
 *  The last ones of the first reading are not new, and the card still has the total then. */
export const isExact = ({ complete, unread, paused }: Reading['reading'], total: number | null) =>
  complete || unread > 0 && total === null && !paused;

/** Newest first. Of the subjects that came up today, the newest one with a message from before today leads. */
export function inOrder(rows: readonly FanSubject[], now: Date) {
  const newest = [...rows].sort((left, right) => Date.parse(right.last_seen) - Date.parse(left.last_seen));
  const lead = newest.find(row => beforeToday(row, now));
  return lead ? [lead, ...newest.filter(row => row !== lead)] : newest;
}

/** What the card shows of each message, and the words of the first tile for the way back to the list. What came next is read with it. */
export const wantedWords = (first: readonly FanSubject[], opened: FanSubject | null, now: Date) =>
  [...opened?.mentions ?? [], ...first.map(row => leadMention(row, now))].flatMap(({ reference, literal_key, next }): WantedWords[] =>
    [{ reference, phrase: literal_key }, ...(next.reference ? [{ reference: next.reference }] : [])]);

/** A subject goes with any of its messages. What came next goes alone. */
export const withoutMessages = (rows: readonly FanSubject[], gone: ReadonlySet<string>) => rows.flatMap((row): FanSubject[] =>
  row.mentions.some(({ reference }) => gone.has(reference.message_ref)) ? [] : [{ ...row, mentions: row.mentions.map(mention =>
    mention.next.reference && gone.has(mention.next.reference.message_ref) ? { ...mention, next: { state: 'unreadable', reference: null } } : mention) }]);

const sameVersion = (left: ReportEvidence, right: ReportEvidence | null) =>
  left.message_ref === right?.message_ref && left.source_version_digest === right.source_version_digest;

/** The height of the first tile depends on its messages, so it keeps those that it was drawn with, but never one that is gone. Its number stays current. */
export function keepFirst(shown: readonly FanSubject[], next: readonly FanSubject[], now: Date) {
  if (!shown.length || !next.length || subjectName(shown[0]) !== subjectName(next[0])) return next;
  const drawn = leadMention(shown[0], now);
  const there = next[0].mentions.some(mention => sameVersion(drawn.reference, mention.reference)
    && (!drawn.next.reference || sameVersion(drawn.next.reference, mention.next.reference)));
  return there ? [{ ...shown[0], occurrences: next[0].occurrences }, ...next.slice(1)] : next;
}

/** Everything on the screen stays where it is and is brought up to date. New items only join below. */
export function keepPlaces<T extends object>(shown: readonly T[], next: readonly T[], name: (item: T) => unknown): T[] {
  const fresh = new Map(next.map(item => [name(item), item]));
  const kept = shown.flatMap(item => fresh.get(name(item)) ?? []);
  if (!kept.length) return [...next];
  return [...kept, ...next.slice(next.indexOf(kept[kept.length - 1]) + 1).filter(item => !kept.includes(item))];
}
