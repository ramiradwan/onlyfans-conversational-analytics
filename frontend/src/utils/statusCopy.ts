import type {
  AgentStatePayload,
  CatchupFreshness,
  HistoricalCoverage,
  LiveFreshness,
  ProtocolErrorPayload,
  ProjectionState,
  SystemStatePayload,
} from '../protocol';
import { isConfigurationAligned } from './dataReadiness';
import type { Recovery } from './failure';
import { protocolRecovery, recoveryClass } from '../../shared-setup/recovery.js';
import { appError, type Failure } from '../services/startupCopy';

/**
 * Plain-language status copy for creators. Views derive every status sentence from
 * structured state here; diagnostic strings from Brain are never rendered.
 */

export type AgentSummary = Pick<
  AgentStatePayload,
  | 'applied_config_revision'
  | 'applied_history_settings_revision'
  | 'degraded_reason'
  | 'required_config_revision'
  | 'required_history_settings_revision'
  | 'status'
>;

export type ExtensionConnection =
  | 'connected'
  | 'unknown'
  | 'offline'
  | 'not_responding'
  | 'applying_settings'
  | 'settings_problem';

export function extensionConnection(agent: AgentSummary | null): ExtensionConnection {
  if (agent === null) return 'unknown';
  if (agent.status === 'disconnected') return 'offline';
  if (agent.status === 'stale') return 'not_responding';
  if (!isConfigurationAligned(agent)) return 'applying_settings';
  return agent.degraded_reason ? 'settings_problem' : 'connected';
}

export interface StatusMessage {
  detail: string;
  severity: 'error' | 'warning' | 'info';
  title: string;
}

export const EXTENSION_LABELS = ['Connected', 'Catching up', 'Checking…', 'Not connected', 'Not responding', 'Applying settings', 'Needs attention'] as const;

export function extensionLabel(connection: ExtensionConnection): (typeof EXTENSION_LABELS)[number] {
  switch (connection) {
    case 'connected':
      return 'Connected';
    case 'unknown':
      return 'Checking…';
    case 'offline':
      return 'Not connected';
    case 'not_responding':
      return 'Not responding';
    case 'applying_settings':
      return 'Applying settings';
    case 'settings_problem':
      return 'Needs attention';
  }
}

/** What follows when the app couldn't prepare the inbox and the counts. Only a new start rebuilds a damaged inbox.
 * Null while nothing failed. */
export function preparationRecovery(system: Pick<SystemStatePayload, 'readiness' | 'processing_mode' | 'detail'> | null) {
  return (system?.readiness !== 'unavailable' ? null : system.detail === 'projection_damaged' ? 'restart'
    : system.processing_mode === 'resyncing' ? 'repeats' : 'none') satisfies Recovery | null;
}

export function inboxFailure(missing: 'conversations' | 'dashboard', state: {
  protocolError: (Pick<ProtocolErrorPayload, 'code' | 'fatal'> & { since?: number }) | null;
  projection: Pick<ProjectionState, 'status'>;
  system: (NonNullable<Parameters<typeof preparationRecovery>[0]> & { updated_at?: string }) | null;
}): Failure | null {
  const { system, protocolError } = state;
  const recovery = preparationRecovery(system);
  if (recovery === 'none' || state.projection.status === 'unavailable') return { missing, recovery: 'none' };
  if (recovery) return { missing, recovery, answer: system?.detail ?? undefined,
    since: system?.updated_at ? Date.parse(system.updated_at) : undefined };
  if (!protocolError || protocolError.fatal || protocolError.code === 'unsupported_version') return null;
  return { missing, recovery: 'invalid', answer: protocolError.code, since: protocolError.since };
}

export function catchingUp(state: { messagesVerified?: boolean; catchupFreshness?: CatchupFreshness | null }) {
  return !state.messagesVerified && state.catchupFreshness?.reason !== 'history_off';
}

export function browserSummary(connection: ExtensionConnection, browser: AgentStatePayload['browser'], checkingMessages = false) {
  if (connection !== 'connected') return extensionLabel(connection);
  if (!browser) return 'Checking…';
  if (browser.legal_review_required || browser.site_access !== 'granted') return 'Needs attention';
  return browser.capture === 'paused' ? 'Paused' : browser.capture === 'off' ? 'Off' : checkingMessages ? 'Catching up' : 'Connected';
}

export const SOFTWARE_UPDATE_REQUIRED_TEXT = 'Update Conversation Analytics to continue.';

export function protocolErrorText(error: Pick<ProtocolErrorPayload, 'code' | 'fatal'>): string {
  const classification = recoveryClass(protocolRecovery, error.code);
  if (classification === 'authentication_required') return 'You were signed out.';
  if (classification === 'version_incompatible') return 'The app and this page use different versions.';
  return error.fatal
    ? 'The app couldn’t continue the connection.'
    : appError;
}

/** True until the creator has started message history for the first time. */
export function setupIncomplete(coverage: Pick<HistoricalCoverage, 'phase' | 'status'>): boolean {
  return coverage.status !== 'complete' && coverage.phase === 'not_started';
}

export function insightsLabel(projection: ProjectionState): string {
  if (projection.status === 'unavailable' || projection.status === 'degraded') return 'Not available';
  if (projection.status === 'pending' || projection.projected_revision < projection.canonical_revision) {
    return 'Updating';
  }
  return 'Insights updated';
}

export function newMessagesLabel(freshness: Pick<LiveFreshness, 'status'>): string {
  if (freshness.status === 'current') return 'Up to date';
  return freshness.status === 'delayed' ? 'Delayed' : 'Waiting';
}
