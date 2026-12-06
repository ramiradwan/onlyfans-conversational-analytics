import type { RecurringProgress } from './recurringProgress';

const windowMs = 15 * 60_000;
const staleMs = 60_000;
const minimumMessages = 500;

/** A gap, changed scan, or minute without a completion starts a fresh measurement. */
export class ReadingRate {
  private samples: { time: number; count: number }[] = [];
  private scope = '';
  private lastChange = 0;
  private previouslyShown = false;

  observe(progress: RecurringProgress | null, time: number) {
    // A read without progress keeps the measurement and any withdrawn estimate.
    if (!progress) return { minutes: null, lostEstimate: this.previouslyShown };
    const scope = JSON.stringify([progress.account_ref, progress.profile_sha256, progress.enrollment_id,
      progress.source_revision, progress.discovered]);
    if (scope !== this.scope) { this.samples = []; this.previouslyShown = false; this.scope = scope; }
    let minutes: number | null = null;
    if (!progress.scan_complete || progress.mode !== 'enabled' || (!progress.running && !progress.pending)) {
      this.samples = [];
    } else {
      const count = progress.assessed + progress.partly_read + progress.unreadable;
      const last = this.samples.at(-1);
      if (last && (time < last.time || time - last.time > staleMs || count < last.count)) this.samples = [];
      if (!this.samples.length || count !== last?.count) this.lastChange = time;
      if (time - this.lastChange >= staleMs) this.samples = [];
      this.samples.push({ time, count });
      while (this.samples.length > 1 && this.samples[1].time <= time - windowMs) this.samples.shift();
      const first = this.samples[0];
      const gain = count - first.count;
      const remaining = progress.discovered - count;
      if (progress.running && remaining > 0 && (this.previouslyShown || remaining >= minimumMessages)
          && gain >= minimumMessages && time - first.time >= windowMs) {
        minutes = Math.max(1, Math.round(remaining * (time - first.time) / (gain * 60_000)));
        this.previouslyShown = true;
      }
    }
    return { minutes, lostEstimate: this.previouslyShown && minutes === null };
  }
}
