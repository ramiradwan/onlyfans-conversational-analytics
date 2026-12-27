import { coverageRecovery, firstResultRecovery, recoveryClass } from '../../shared-setup/recovery.js';
import type {
  AgentStatePayload,
  AnalyticsMetric,
  BrowserSurfacePayload,
  CatchupFreshness,
  HistoricalCoverage,
  ProjectionState,
} from '../protocol';
import type { BridgeTransportState } from '../store/transportStore';

export interface DataReadiness {
  coverage: HistoricalCoverage;
  projection: ProjectionState;
  configurationAligned: boolean;
  verified?: boolean;
}

type ConfigurationRevisions = Pick<
  AgentStatePayload,
  | 'applied_config_revision'
  | 'applied_history_settings_revision'
  | 'required_config_revision'
  | 'required_history_settings_revision'
>;

export function isConfigurationAligned(agent: ConfigurationRevisions | null): boolean {
  return (
    agent !== null &&
    agent.applied_config_revision !== null &&
    agent.required_config_revision === agent.applied_config_revision &&
    agent.applied_history_settings_revision !== null &&
    agent.required_history_settings_revision === agent.applied_history_settings_revision
  );
}

/** Whether the extension may collect messages now. */
export function collectionOn(browser: BrowserSurfacePayload | null | undefined): boolean {
  return browser?.capture === 'active' && browser.site_access === 'granted' && !browser.legal_review_required;
}

/** A routine check can run without a gap. A current status can exclude specific chats. */
export function currentCheck(check: CatchupFreshness | null | undefined): check is CatchupFreshness {
  return check?.status === 'current' && check.uncertain_since === null && Boolean(check.last_closed_at && check.observing_since)
    && (check.check_id === null || check.unreadable_chats !== undefined)
    && (check.reason === null ? !check.unreadable_chats
      : check.reason === 'chats_unreadable' && (check.unreadable_chats ?? 0) > 0);
}

export function messagesCurrent(state: Pick<BridgeTransportState, 'projection' | 'liveFreshness' | 'readModelState'
  | 'connection' | 'viewRevision'> & Partial<Pick<BridgeTransportState, 'catchupFreshness' | 'creatorAccountId'>>
  & { agent: (ConfigurationRevisions & Partial<AgentStatePayload>) | null }) {
  const { agent, catchupFreshness: check, liveFreshness: live, projection } = state;
  return state.viewRevision !== null && state.connection === 'connected' && state.readModelState === 'realtime'
    && currentCheck(check) && live.status === 'current' && live.pending_count === 0
    && Boolean(live.last_observed_at && live.expires_at && Date.parse(live.expires_at) > Date.now())
    && projection.status === 'current' && projection.projected_revision >= projection.canonical_revision
    && agent?.status === 'connected' && Boolean(agent.connection_id) && agent.creator_account_id === state.creatorAccountId
    && !agent.degraded_reason && isConfigurationAligned(agent) && collectionOn(agent.browser);
}

export function isFullyCurrent(readiness: DataReadiness): boolean {
  return (
    readiness.verified === true && readiness.coverage.status === 'complete' &&
    readiness.projection.status === 'current' &&
    readiness.projection.projected_revision >= readiness.projection.canonical_revision &&
    readiness.configurationAligned
  );
}

/**
 * Additive metrics remain useful during backfill, but must be labelled as lower bounds.
 * An unproven zero is unknown, never an exact zero.
 */
export function formatAdditiveMetric(
  metric: AnalyticsMetric | null | undefined,
  readiness: DataReadiness,
  formatter = new Intl.NumberFormat().format,
): string {
  if (
    metric?.value === null ||
    metric?.value === undefined ||
    readiness.projection.status !== 'current' ||
    metric.projection_revision !== readiness.projection.projected_revision
  ) {
    return '—';
  }
  if (metric.basis === 'synced_subset' && metric.value === 0) return 'None yet';
  if (metric.value === 0 && !isFullyCurrent(readiness)) return '—';
  return `${formatter(metric.value)}${metric.basis === 'synced_subset' ? '+' : ''}`;
}

export interface MetricEvidence {
  asOf: string;
  observedEnd: string | null;
  observedStart: string | null;
  partial: boolean;
  revision: number;
}

/** Combines metric envelopes into one conservative basis: partial if any is partial, oldest as-of, lowest revision. */
export function summarizeMetricEvidence(
  metrics: readonly (AnalyticsMetric | null | undefined)[],
): MetricEvidence | null {
  const present = metrics.filter((metric): metric is AnalyticsMetric => Boolean(metric));
  if (present.length === 0) return null;
  const oldest = present.reduce((current, metric) =>
    Date.parse(metric.as_of) < Date.parse(current.as_of) ? metric : current,
  );
  return {
    asOf: oldest.as_of,
    observedEnd: oldest.observed_range.end,
    observedStart: oldest.observed_range.start,
    partial: present.some((metric) => metric.basis !== 'complete'),
    revision: Math.min(...present.map((metric) => metric.projection_revision)),
  };
}

const COVERAGE_REASON_TEXT: Record<string, string> = {
  consent_revoked: 'Message history sync was turned off.',
  configuration_not_applied: 'The browser extension hasn’t applied your latest settings yet.',
  history_sync_paused: 'Message history sync is paused.',
};

export function humanizeProjectionReason(
  reason: string | null,
  whenAbsent: string,
  overrides?: Record<string, string>,
): string {
  if (reason === null) return whenAbsent;
  // Projection reasons do not establish active work or a customer remedy.
  // The caller's state title carries availability; only explicit copy adds detail.
  return recoveryClass(firstResultRecovery, reason) !== 'invariant_failed' || Object.hasOwn(firstResultRecovery, reason)
    ? overrides && Object.hasOwn(overrides, reason) ? overrides[reason] : ''
    : '';
}

export function humanizeCoverageReason(reason: string | null, whenAbsent: string): string {
  if (reason === null) return whenAbsent;
  return recoveryClass(coverageRecovery, reason) !== 'invariant_failed' && Object.hasOwn(COVERAGE_REASON_TEXT, reason)
    ? COVERAGE_REASON_TEXT[reason] : whenAbsent;
}

/** Report progress only while there is a known total and more history to read. */
export function coverageProgressPercent(coverage: HistoricalCoverage): number | null {
  if (coverage.phase === 'complete') return coverage.status === 'complete' ? 100 : null;
  const total = coverage.discovered_conversations;
  if (coverage.phase !== 'backfilling' || total === null || total <= 0
    || coverage.complete_conversations >= total) return null;
  return Math.min(99, Math.round(coverage.complete_conversations / total * 100));
}

export function coverageProgressLabel(coverage: HistoricalCoverage): string {
  if (coverage.phase === 'complete') {
    const total = coverage.discovered_conversations;
    if (coverage.status !== 'complete' && !coverage.complete_conversations) return 'Some messages may be missing';
    if (total === null) return coverage.status === 'complete' ? 'History saved' : 'History incomplete';
    const format = new Intl.NumberFormat('en-US').format;
    const count = coverage.status === 'complete' ? format(total) : `${format(coverage.complete_conversations)} of ${format(total)}`;
    return `History saved for ${count} ${total === 1 ? 'chat' : 'chats'}`;
  }
  if (coverage.phase === 'paused') return 'History paused';
  if (coverage.phase === 'blocked') return 'History needs attention';
  if (coverage.phase === 'not_started') return 'History not started';
  const percent = coverageProgressPercent(coverage);
  if (percent !== null) return `History ${percent}% synced`;
  if (coverage.phase === 'discovering') return 'Finding conversations';
  if (coverage.phase === 'backfilling' && coverage.discovered_conversations !== null
    && coverage.complete_conversations >= coverage.discovered_conversations) return 'Checking saved history';
  return coverage.phase === 'repairing' ? 'Checking message history' : 'Syncing history';
}
