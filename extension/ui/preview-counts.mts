import type { PreviewSummary } from '../runtime/preview-metrics.mts';

const weekday = new Intl.DateTimeFormat('en-US', { weekday: 'short', timeZone: 'UTC' });

/** The worker omits empty UTC days. Older replies only contain a total. */
export function previewDays(summary: PreviewSummary, now = new Date()) {
  if (!summary?.message_observations || !summary.days?.length) return [];
  const counts = new Map(summary.days.map(day => [day.day, day.message_observations]));
  const days = Array.from({ length: 7 }, (_, index) => {
    const date = new Date(now);
    date.setUTCDate(date.getUTCDate() - 6 + index);
    const day = date.toISOString().slice(0, 10);
    return { day, label: weekday.format(date), count: counts.get(day) ?? 0 };
  });
  // Don't fill gaps with zero when the snapshot doesn't cover this calendar.
  if (days.reduce((sum, day) => sum + day.count, 0) !== summary.message_observations) return [];
  const peak = Math.max(...days.map(day => day.count));
  const ranked = !summary.limited && days.filter(day => day.count === peak).length === 1;
  return days.map(day => ({ ...day, share: day.count / peak, highest: ranked && day.count === peak }));
}
