import type {
  AgentStatePayload,
  HistoricalCoverage,
  LiveFreshness,
  ProtocolErrorPayload,
  ProjectionState,
} from '../protocol';
import { isConfigurationAligned } from './dataReadiness';
import { protocolRecovery, recoveryClass } from '../../shared-setup/recovery.js';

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

const EXTENSION_ISSUES: Record<Exclude<ExtensionConnection, 'connected' | 'unknown'>, StatusMessage> = {
  offline: {
    title: 'Connection interrupted',
    detail: 'New messages cannot reach this app while the extension is disconnected.',
    severity: 'warning',
  },
  not_responding: {
    title: 'Browser extension not responding',
    detail: 'The app has not received a recent extension response.',
    severity: 'warning',
  },
  applying_settings: {
    title: 'Applying your settings',
    detail: 'Waiting for the browser extension to apply your latest settings.',
    severity: 'info',
  },
  settings_problem: {
    title: 'Browser extension needs attention',
    detail: 'It couldn’t apply your latest settings, so new messages may be delayed.',
    severity: 'warning',
  },
};

export function extensionIssue(connection: ExtensionConnection): StatusMessage | null {
  return connection === 'connected' || connection === 'unknown' ? null : EXTENSION_ISSUES[connection];
}

export const EXTENSION_LABELS = ['Connected', 'Catching up', 'Reconnecting…', 'Checking…', 'Not connected', 'Not responding', 'Applying settings', 'Needs attention'] as const;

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

export function browserSummary(connection: ExtensionConnection, browser: AgentStatePayload['browser'], current = true) {
  if (connection !== 'connected') return extensionLabel(connection);
  if (!browser) return 'Checking…';
  if (browser.legal_review_required || browser.site_access !== 'granted') return 'Needs attention';
  return browser.capture === 'paused' ? 'Paused' : browser.capture === 'off' ? 'Off' : current ? 'Connected' : 'Catching up';
}

export const SOFTWARE_UPDATE_REQUIRED_TEXT = 'Update Conversation Analytics to continue.';

export function protocolErrorText(error: Pick<ProtocolErrorPayload, 'code' | 'fatal'>): string {
  const classification = recoveryClass(protocolRecovery, error.code);
  if (classification === 'authentication_required') return 'You were signed out.';
  if (classification === 'version_incompatible') return 'The app and this page use different versions.';
  return error.fatal
    ? 'The app couldn’t continue the connection.'
    : 'We couldn’t open the latest update.';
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
