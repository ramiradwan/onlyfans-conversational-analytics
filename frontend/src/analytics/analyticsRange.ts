const DAY_MS = 86_400_000;

/** Chosen UTC days, both included. An empty day leaves its side open. */
export interface AnalyticsDates {
  startDate: string;
  endDate: string;
}

/** The last UTC days, which move on with the calendar, or chosen days. */
export type AnalyticsDateRange = { days: 30 | 90 } | AnalyticsDates;

export const lastMonth: AnalyticsDateRange = { days: 30 };
export const allTime: AnalyticsDates = { startDate: '', endDate: '' };

/** The UTC days of a range now. Analytics opens on the last 30 days, so they stand in until the range is decided. */
export function rangeDates(range: AnalyticsDateRange | null): AnalyticsDates {
  const chosen = range ?? lastMonth;
  if (!('days' in chosen)) return chosen;
  const day = (back: number) => new Date(Date.now() - back * DAY_MS).toISOString().slice(0, 10);
  return { startDate: day(chosen.days - 1), endDate: day(0) };
}
