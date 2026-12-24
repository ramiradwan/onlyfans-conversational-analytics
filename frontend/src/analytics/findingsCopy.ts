import { instantMicros, type FindingsDirection, type FindingsResponse, type FindingsTask, type NavigationGroupRow } from './findingsContract';
import { formatCount as n, formatDateLabel, formatMessageTime } from './formatAnalytics';

export type Topic = FindingsTask['rows'][number];
export const HEADLINE_LABEL_LIMIT = 40;
export const CARD_ROWS = 3;
export const MESSAGES_PER_PAGE = 10;
export const from = { inbound: 'Fans', outbound: 'You', all: 'Both' };
export const labels = {
  tab: 'Topics', direction: 'Messages from', show: 'Show', groups: 'Groups', all: 'All',
  first: 'Your first insights are ready', seen: 'Insights', checking: 'Checking insights…',
  unavailable: 'Insights aren’t available right now.', keepsTrying: 'The app keeps trying.', waiting: 'Your topics aren’t ready yet.',
  count: 'How this is counted', retry: 'Try again', close: 'Close', next: 'Next', previous: 'Previous',
  nextMessages: 'Next messages', previousMessages: 'Previous messages', opening: 'Opening messages…',
  noMessages: 'No messages to show.', failed: 'We couldn’t open these messages.',
  partial: 'Partly read', repeat: 'Same message', one: 'All from one conversation',
  partly: 'Only in partly read messages', denominator: 'Percentages count the messages read in full.',
  include: 'Message counts also include partly read messages.',
  summary: 'The Summary tab uses its own list of topics, so the two can differ.',
};
export const taskWords = {
  message_topics: { title: 'Topics', action: 'See all topics', all: 'All topics', missing: 'Unnamed topic',
    list: 'Most common topics', ranked: 'Topics, most common first',
    overlap: 'A message can be about more than one topic, so percentages can add up to more than 100%.' },
  concept_mentions: { title: 'Mentions', action: 'See all mentions', all: 'All mentions', missing: 'Unnamed mention',
    list: 'Most common mentions', ranked: 'Mentions, most common first',
    overlap: 'A message can mention more than one thing, so percentages can add up to more than 100%.' },
};
const mentions = (task: FindingsTask) => task.task === 'concept_mentions';
export const nameOf = (task: FindingsTask, row: Topic) => row.label_status === 'resolved' ? row.display_label : taskWords[task.task].missing;
const byName = (a: Topic, b: Topic) => a.display_label.localeCompare(b.display_label);
export const rankRows = (task: FindingsTask) => task.rows.filter(row => row.supporting_messages > 0).sort((a, b) =>
  b.complete_supporting_messages - a.complete_supporting_messages || b.supporting_messages - a.supporting_messages || byName(a, b));
export const notFound = (task: FindingsTask) => task.rows.filter(r => !r.supporting_messages && r.label_status === 'resolved').sort(byName);
export const notFoundTitle = (task: FindingsTask) => task.availability === 'current' ? 'Didn’t come up'
  : task.availability === 'pending' ? 'Not found so far' : 'Not found in the messages read';

export function shownTask({ tasks }: FindingsResponse) {
  const hasFull = (task: FindingsTask) => task.rows.some(row => row.complete_supporting_messages > 0);
  return tasks.find(t => !mentions(t) && hasFull(t)) ?? tasks.find(hasFull)
    ?? tasks.find(t => t.rows.some(row => row.supporting_messages > 0)) ?? tasks[0];
}

export function headline(result: FindingsResponse, task: FindingsTask, pending = task.availability === 'pending') {
  const { direction } = result;
  if (!task.eligible_messages) {
    if (!task.scan_complete) return 'No messages found yet for these dates';
    return direction === 'inbound' ? 'No results from fans for these dates'
      : direction === 'outbound' ? 'No results from you for these dates' : 'No results for these dates';
  }
  const [leader, second] = rankRows(task);
  const noun = mentions(task) ? 'mentions' : 'topics';
  if (!leader) {
    if (!task.complete_messages) return pending ? `No ${noun} yet` : 'These messages couldn’t be read in full';
    if (pending) return `No ${noun} found so far`;
    return task.availability === 'current' ? `No ${noun} found in these messages` : `No ${noun} found in the messages read`;
  }
  const name = leader.display_label;
  if (!leader.complete_supporting_messages || leader.complete_supporting_messages === second?.complete_supporting_messages
    || leader.label_status !== 'resolved' || Array.from(name).length > HEADLINE_LABEL_LIMIT) {
    const title = mentions(task) ? 'What gets mentioned' : direction === 'inbound' ? 'What your fans talk about'
      : direction === 'outbound' ? 'What you talk about' : 'What you and your fans talk about';
    return title + (pending ? ' so far' : '');
  }
  if (mentions(task)) return (pending ? 'Mentioned most so far: ' : 'Mentioned most: ') + name;
  const lead = direction === 'inbound' ? 'Fans talk most about ' : direction === 'outbound' ? 'You talk most about ' : 'The most common topic is ';
  return (pending ? 'So far, ' + lead.toLowerCase() : lead) + name;
}

function source(direction: FindingsDirection) {
  return direction === 'inbound' ? ' from fans' : direction === 'outbound' ? ' you sent' : '';
}
function noun(direction: FindingsDirection, count: number) {
  return (count === 1 ? 'message' : 'messages') + source(direction);
}
export function countBasis(direction: FindingsDirection, task: FindingsTask) {
  const full = task.availability === 'current';
  const scanning = task.availability === 'pending' && !task.scan_complete;
  const total = scanning ? task.complete_messages : task.eligible_messages;
  const unit = total === 1 ? ' message' : ' messages';
  return {
    lead: scanning ? 'Based on the ' : 'Based on ',
    amount: (full || scanning ? '' : n(task.complete_messages) + ' of ') + n(total),
    unit, scope: source(direction) + (scanning ? ' read so far.' : '.'),
  };
}

export const pausedWithResults = 'Reading was paused. To read the rest, go to Settings.';

export function countingLine({ direction, processing_mode }: FindingsResponse, task: FindingsTask) {
  const { availability, complete_messages: c, eligible_messages: e, pending_messages: w } = task;
  const paused = availability === 'pending' && processing_mode === 'paused';
  if (!e && paused) return { text: 'Reading was paused. To continue, go to Settings.', icon: 'pause' };
  if (!e && task.scan_complete) return null;
  const total = n(e) + ' ' + noun(direction, e);
  const basis = countBasis(direction, task);
  const counted = basis.lead + basis.amount + basis.unit + basis.scope;
  if (availability === 'current') return { text: counted, icon: null };
  if (availability === 'partial') return { icon: 'info', text: c ? counted : 'None of the ' + total + ' could be read in full.' };
  const text = c ? counted
    : w ? n(w) + ' ' + noun(direction, w) + (w === 1 ? ' is' : ' are') + ' waiting to be read.'
      : paused ? 'No messages have been read in full yet.' : 'Messages are still being found.';
  const status = paused
    ? c ? pausedWithResults : 'Reading was paused. To read them, go to Settings.'
    : 'To pause reading, go to Settings.';
  return { icon: paused ? 'pause' : 'clock', text, status };
}

const percentage = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 0 });
const rounded = (share: number) => percentage.formatToParts(share).find(part => part.type === 'integer')!.value;
export const percentLabel = (share: number) => share > 0 && share < 0.005 ? '<1%' : rounded(share) + '%';
export const rowShare = (row: Topic) => row.complete_supporting_messages ? row.share_of_complete_messages : null;
export const rowTag = (row: Topic) => row.supporting_messages > 1 && row.supporting_conversations === 1 ? 'one-conversation'
  : !row.complete_supporting_messages && row.supporting_messages > 0 ? 'partly-read-only' : null;
const previous = (result: FindingsResponse, task: FindingsTask) => result.comparison.tasks.find(t => t.task === task.task);
export function rowTrend(result: FindingsResponse, task: FindingsTask, row: Topic) {
  const prior = previous(result, task);
  const period = result.comparison.requested_window;
  const share = rowShare(row);
  if (result.comparison.availability !== 'available' || task.availability === 'pending' || prior?.availability === 'pending'
    || !prior?.complete_messages || !period?.end || !period.start || share === null) return null;
  const other = prior.rows.find(r => r.category_id === row.category_id);
  const before = other?.share_of_complete_messages;
  if (before == null || (before === 0 && (prior.availability !== 'current' || other?.supporting_messages))) return null;
  const days = Math.round((Date.parse(period.end) - Date.parse(period.start)) / 86400000);
  if (!days) return null;
  const when = days === 1 ? 'the day before' : 'the ' + n(days) + ' days before';
  if (rounded(share) === rounded(before)) return { direction: 'same', spoken: 'about the same as before', sentence: 'About the same as in ' + when + '.' };
  if (before === 0) return { direction: 'up', spoken: 'didn’t come up in ' + when, sentence: 'It didn’t come up in ' + when + '.' };
  const up = share > before;
  const change = (up ? 'Up' : 'Down') + ' from ' + percentLabel(before);
  return { direction: up ? 'up' : 'down', spoken: change.toLowerCase(), sentence: change + ' in ' + when + '.' };
}
export const spokenShare = (trend: ReturnType<typeof rowTrend>) => ' of messages' + (trend ? ', ' + trend.spoken : '') + '.';

export function messagesSentence(task: FindingsTask, row: Topic) {
  const { supporting_messages: m, supporting_conversations: c, occurrences: o } = row;
  if (!m) return labels.noMessages;
  const prefix = mentions(task) ? n(o) + (o === 1 ? ' mention' : ' mentions') + ' in ' : '';
  return prefix + n(m) + (m === 1 ? ' message' : ' messages') + (c > 1 ? (mentions(task) ? ' across ' : ' in ') + n(c) + ' conversations'
    : m > 1 && c === 1 ? ', all in one conversation' : '') + '.';
}
export const messageTitle = (task: FindingsTask['task'], name: string) => (task === 'message_topics' ? 'Messages about ' : 'Messages that mention ') + name;
export const closeMessages = (name: string) => 'Close messages about ' + name;
export const openMessage = (at: string) => 'Open the message from ' + formatMessageTime(at);
export const pageRange = (page: FindingsResponse['evidence_page']) => n(page.offset + 1) + '–' + n(page.offset + page.items.length) + ' of ' + n(page.total);
export function countLines(task: FindingsTask) {
  return [
    { label: task.scan_complete ? 'Messages' : 'Messages found so far', count: task.eligible_messages },
    { label: 'Read in full', count: task.complete_messages },
    { label: 'Partly read', count: task.partial_messages },
    { label: 'Waiting to be read', count: task.pending_messages },
    { label: 'Couldn’t be read', count: task.failed_messages },
    { label: 'The app can’t read', count: task.unsupported_messages },
    { label: 'Unclear results', count: task.uncertain_messages },
  ].filter((line, index) => index < 2 || line.count > 0);
}
export function groupSentence(task: FindingsTask, group: Pick<NavigationGroupRow, 'share_of_complete_messages'>) {
  const share = group.share_of_complete_messages;
  return share === null ? null : percentLabel(share) + (mentions(task) ? ' of messages mention at least one of these.' : ' of messages are about at least one of these.');
}

const dates = (period: FindingsResponse['effective_window']) => period.start && period.end
  ? formatDateLabel(period.start, 'UTC') + ' – ' + formatDateLabel(period.end, 'UTC') : null;
export function dateLine(result: FindingsResponse) {
  const period = dates(result.effective_window);
  return period ? (result.direction === 'outbound' ? 'Messages you sent' : result.direction === 'inbound' ? 'Messages from fans' : 'Messages') + ', ' + period + '.' : null;
}
export function compareNote(result: FindingsResponse, task: FindingsTask) {
  const { requested_window, unavailable_reason } = result.comparison;
  if (unavailable_reason) return {
    unbounded_window: 'To see what is rising, choose a start and an end date.',
    zero_width_window: 'To see what is rising, choose a longer date range.',
    window_out_of_range: 'These dates start too early to compare with the time before.',
  }[unavailable_reason];
  const prior = previous(result, task);
  if (!prior || !requested_window) return null;
  if (prior.availability === 'pending' || (task.availability === 'pending' && prior.complete_messages)) return 'Arrows show once every message is read.';
  if (!requested_window.start || !requested_window.end) return null;
  const start = formatDateLabel(requested_window.start, 'UTC');
  // The earlier period excludes its end. Preserve any included fraction below a millisecond.
  const last = Date.parse(requested_window.end) - (instantMicros(requested_window.end) % 1000n === 0n ? 1 : 0);
  const end = formatDateLabel(new Date(last).toISOString(), 'UTC');
  const period = start === end ? start : start + ' – ' + end;
  if (!prior.complete_messages) return 'No messages from ' + period + ' were read in full, so there is nothing to compare.';
  return 'Arrows compare with ' + period + ', the same length of time just before.' + (prior.availability === 'partial'
    ? ' ' + n(prior.complete_messages) + ' of ' + n(prior.eligible_messages) + ' messages from then were read.' : '');
}
