import { currentCheck } from './dataReadiness';
import type { MissingPart } from './failure';
import type { preparationRecovery } from './statusCopy';
import { formatTimestamp } from '../components/inbox/inboxModel';
import type { CatchupFreshness } from '../protocol';
import { failureWords, quitAndOpen, readLabel, readTitle } from '../services/startupCopy';
import type { BridgeConnectionState } from '../store/transportStore';

export interface FreshnessPresentation {
  label: string;
  title: string;
  sentence: string;
  icon: 'none' | 'dot' | 'ring' | 'ring-active' | 'pause';
  tone: 'settled' | 'checking' | 'unknown' | 'attention' | 'user' | 'error';
  action?: { label: string; destination: 'settings' | 'creator' | 'setup' };
  /** What the details say about something that isn't here because a read fails. */
  missing?: MissingPart;
}
export interface FreshnessInput {
  freshness: CatchupFreshness | null | undefined;
  bridge: BridgeConnectionState;
  /** The extension stayed away for longer than the grace. */
  interrupted?: boolean;
  /** Nothing has come from the program yet. */
  first?: boolean;
  /** Why the app couldn’t prepare the inbox. */
  preparation?: Exclude<ReturnType<typeof preparationRecovery>, 'repeats'>;
  snapshotUsable: boolean;
  now: Date;
  timeZone: string;
}
export const viewerTimeZone = () => Intl.DateTimeFormat().resolvedOptions().timeZone;

export function formatSlotDateTime(iso: string, now: Date, timeZone: string): string | null {
  const date = new Date(iso);
  if (!Number.isFinite(date.getTime())) return null;
  const formatter = new Intl.DateTimeFormat('fi-FI', { timeZone, day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  const parts = (value: Date) => Object.fromEntries(formatter.formatToParts(value).map(({ type, value: part }) => [type, part]));
  const p = parts(date);
  return `${p.day}.${p.month}${p.year === parts(now).year ? '' : `.${p.year}`} ${p.hour}.${p.minute}`;
}

const settings = { label: 'Open settings', destination: 'settings' as const };
const creator = { label: 'Open OnlyFans', destination: 'creator' as const };
const extension = { label: 'Open extension', destination: 'setup' as const };
const paused: Record<string, FreshnessPresentation> = {
  history_off: { label: 'Message history is off', title: 'Message history is off', sentence: 'The app can’t check for missed messages.', icon: 'dot', tone: 'unknown' },
  user_paused: { label: 'Paused by you', title: 'Paused by you', sentence: 'New messages are not collected until you resume.', icon: 'pause', tone: 'user', action: settings },
  consent_needed: { label: 'Collection consent needed', title: 'Consent needed', sentence: 'Review the updated terms to resume collection.', icon: 'dot', tone: 'attention', action: extension },
  extension_offline: { label: 'Extension not connected', title: 'Extension not connected', sentence: 'The app has no current connection to the browser extension.', icon: 'dot', tone: 'attention' },
  no_onlyfans_tab: { label: 'Paused · open OnlyFans', title: 'No OnlyFans tab', sentence: 'Open your creator account in the browser to resume.', icon: 'dot', tone: 'attention', action: creator },
  onlyfans_sleeping: { label: 'Paused · OnlyFans sleeping', title: 'OnlyFans tab is sleeping', sentence: 'Your browser paused the tab. Open it to resume.', icon: 'dot', tone: 'attention', action: creator },
  account_changed: { label: 'Paused · account changed', title: 'Account changed', sentence: 'The OnlyFans tab is signed in to a different account.', icon: 'dot', tone: 'attention', action: { ...settings, label: 'Review in Settings' } },
  applying_settings: { label: 'Applying collection settings', title: 'Applying settings', sentence: 'The extension is applying your latest settings.', icon: 'dot', tone: 'attention' },
  capture_off: { label: 'Collection off', title: 'Collection is off', sentence: 'New messages are off in the browser extension.', icon: 'pause', tone: 'user', action: settings },
  extension_outdated: { label: 'Message checks unavailable', title: 'Message checks unavailable', sentence: 'The extension has not reported support for automatic message checks.', icon: 'dot', tone: 'attention' },
};
export const collectionRestriction = (reason: 'capture_off' | 'user_paused'): FreshnessPresentation => paused[reason]!;
const unknown: FreshnessPresentation = { label: 'Catching up', title: 'Catching up', sentence: 'New messages appear here as the app catches up.', icon: 'ring', tone: 'unknown' };
const unprepared: Record<NonNullable<FreshnessInput['preparation']>, FreshnessPresentation> = {
  restart: { label: readLabel('conversations'), title: readTitle('conversations'), sentence: quitAndOpen, icon: 'dot', tone: 'attention' },
  none: { label: 'Conversations unavailable', title: failureWords({ missing: 'conversations', recovery: 'none' }).title, sentence: '', icon: 'none', tone: 'unknown' },
};
/** A header without a status. Its region keeps the size. */
export const noStatus: FreshnessPresentation = { label: '', title: '', sentence: '', icon: 'ring', tone: 'unknown' };
// Only a connection failure belongs here. A page reports its own missing results.
export function missingStatus(missing: MissingPart, now: Date, timeZone: string): FreshnessPresentation {
  const label = missing.shown != null ? 'Updated ' + formatTimestamp(new Date(missing.shown).toISOString(), now, timeZone) : 'Some things couldn’t load';
  return { label, title: label, icon: 'ring', tone: 'unknown', sentence: '', missing };
}
const behind: Record<string, string> = {
  daily_cap: 'Today’s checks are used up. The next check runs tomorrow.',
  check_incomplete: 'The app hasn’t finished checking your messages.',
  not_observing: 'The extension is not currently observing new messages.',
};

export function presentFreshness({ freshness, bridge, interrupted, first, preparation, snapshotUsable, now, timeZone }: FreshnessInput): FreshnessPresentation {
  if (bridge !== 'connected') return noStatus;
  if (interrupted) return paused.extension_offline!;
  if (preparation) return unprepared[preparation];
  if (first) return noStatus;
  if (!snapshotUsable || !freshness) return unknown;
  if (freshness.status === 'paused') return paused[freshness.reason ?? ''] ?? {
    label: 'Paused · needs attention', title: 'Needs attention', sentence: 'New messages are paused. Open Settings to see what to do.', icon: 'dot', tone: 'attention', action: settings,
  };
  if (freshness.status === 'checking') {
    return { label: 'Checking messages', title: 'Checking messages', icon: 'ring-active', tone: 'checking',
      sentence: freshness.reason === 'canary' ? 'Running the routine hourly check.' : 'Looking for messages the app may have missed.' };
  }
  if (freshness.status === 'behind') {
    const date = freshness.uncertain_since && formatSlotDateTime(freshness.uncertain_since, now, timeZone);
    if (!date) return freshness.reason === 'check_incomplete' ? { ...unknown, sentence: behind.check_incomplete } : unknown;
    return { label: `Behind since ${date}`, title: 'Messages may be missing', sentence: behind[freshness.reason ?? ''] ?? '',
      icon: 'dot', tone: 'attention', ...(freshness.reason === 'not_observing' ? { action: creator } : {}) };
  }
  if (!currentCheck(freshness)) return unknown;
  const count = freshness.unreadable_chats;
  if (count) {
    const label = count === 1 ? '1 chat incomplete' : `${new Intl.NumberFormat('en-US').format(count)} chats incomplete`;
    return { label, title: label, sentence: 'Other chats are up to date. No action needed.', icon: 'dot', tone: 'unknown' };
  }
  return { label: 'Up to date', title: 'Up to date', sentence: 'Messages are current while the browser is observing them.', icon: 'dot', tone: 'settled' };
}

export function freshnessRows(freshness: CatchupFreshness | null | undefined, now: Date, timeZone: string) {
  if (!freshness) return [];
  const facts = [
    ['Messages may be missing since', freshness.uncertain_since],
    ['Last checked', freshness.last_closed_at], ['Watching since', freshness.observing_since],
  ];
  return facts.flatMap(([label, date]) => {
    const value = date && formatSlotDateTime(date, now, timeZone);
    return value ? [{ label: label!, value }] : [];
  });
}
