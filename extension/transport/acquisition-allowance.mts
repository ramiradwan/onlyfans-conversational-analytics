import type { CatchupControl, RequestCounters } from './acquisition-types.mts';

export const REQUEST_CATEGORIES = Object.freeze(['canary_list', 'catchup_list', 'catchup_messages',
  'history_list', 'history_messages', 'identity', 'retries'] as const);
export const emptyCounters = (): RequestCounters => ({
  canary_list: 0, catchup_list: 0, catchup_messages: 0, history_list: 0,
  history_messages: 0, identity: 0, retries: 0,
});

type Update = (state: CatchupControl) => void | Promise<void>;
type Category = Exclude<keyof RequestCounters, 'retries'>;
interface Reservation {
  automatic?: boolean;
  retry?: boolean;
  checkOnly?: boolean;
  requirePageCapacity?: boolean;
}
// A restored account needs fresh grants and a new inventory. Keep all request
// debits, retry delays and unreported counters across the restart.
export function resetForRecovery(state: CatchupControl) {
  state.recovering = true;
  state.history_pending = false;
  state.begin_request_id = null;
}

interface AllowanceOptions {
  outbox: { updateAcquisitionState(work: Update): Promise<CatchupControl> };
  clock?: () => number;
  dailyCap?: number;
}

export class AcquisitionAllowance {
  readonly outbox: AllowanceOptions['outbox'];
  readonly clock: () => number;
  readonly dailyCap: number;

  constructor({ outbox, clock = Date.now, dailyCap = 1000 }: AllowanceOptions) {
    this.outbox = outbox;
    this.clock = clock;
    this.dailyCap = dailyCap;
  }

  update(work: Update) { return this.outbox.updateAcquisitionState(work); }

  canReserve(category: Category, limit: number, options: Reservation = {}) {
    return this.reserve(category, limit, { ...options, checkOnly: true });
  }

  async reserve(category: Category, limit: number, {
    automatic = false, retry = false, checkOnly = false, requirePageCapacity = false,
  }: Reservation = {}) {
    let allowed = false;
    await this.update(state => {
      const now = this.clock();
      if (now < (state.recovery_not_before ?? 0)) return;
      delete state.recovery_not_before;
      const minute = Math.floor(now / 60_000);
      const day = new Date(now).toISOString().slice(0, 10);
      state.days ??= {};
      const daily = state.days[day] ??= { requests: emptyCounters(), automatic: 0 };
      if (state.minute !== minute) { state.minute = minute; state.used = 0; }
      state.used ??= 0;
      const page = category !== 'identity';
      const chargeDaily = automatic || state.recovering === true;
      const reserveHistory = automatic && state.history_pending === true
        && now - (state.history_at ?? 0) >= 300_000 ? 1 : 0;
      if ((page || requirePageCapacity) && state.used >= Math.max(0, limit - reserveHistory)) return;
      if (chargeDaily && daily.automatic >= this.dailyCap) return;
      if (checkOnly) { allowed = true; return; }
      if (page) state.used++;
      if (chargeDaily) daily.automatic++;
      if (category.startsWith('history_')) state.history_at = now;
      daily.requests[category]++;
      if (retry) daily.requests.retries++;
      allowed = true;
    });
    return allowed;
  }

  historyPending(value: boolean) { return this.update(state => { state.history_pending = value; }); }
}
