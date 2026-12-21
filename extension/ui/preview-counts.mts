import type { PreviewSummary } from '../runtime/preview-metrics.mts';

type Counts = Partial<Pick<PreviewSummary, 'message_observations' | 'chat_observations' | 'inbound_observations' | 'outbound_observations'>>;

/** The owner stores calendar days in UTC; older responses have aggregate counts only. */
export function previewCounts(summary: Partial<PreviewSummary> | null | undefined, now = new Date()): {
  label: string; counts: Counts;
} {
  if (!Array.isArray(summary?.days)) return { label: 'Last seven days', counts: summary ?? {} };
  const day = now.toISOString().slice(0, 10);
  const counts = summary.days.find((value) => value.day === day) ?? {};
  return { label: 'Today (UTC)', counts };
}
