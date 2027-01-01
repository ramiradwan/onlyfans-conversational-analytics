/** STORY ONLY: production shell and views composed with deterministic journey fixtures. */
import { useEffect, useMemo, useState, useSyncExternalStore } from 'react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import { storyAnalyticsState, storyDiskFullState, type StoryAnalyticsStateKey } from './analyticsFixtures';
import type { DesktopSnapshot, DesktopState } from '../../onboarding/client.js';
import { validateDocument } from '../../onboarding/generated-contract';
import type { WebAuthnApi } from '../../shared-setup/webauthn';
import { lastMonth, type AnalyticsReadState } from '../analytics';
import { AnalyticsPresentation } from '../components/analytics';
import { AppShell } from '../layouts/AppShell';
import type {
  AgentStatePayload,
  AnalyticsMetric,
  ConversationSummary,
  HistorySettings,
  MessagePageResponse,
  StateSnapshotPayload,
} from '../protocol';
import type { CapabilityLicenseApi } from '../services/capabilityLicenseApi';
import type {
  CompanionPairingApi,
  CompanionPairingStatus,
} from '../services/companionPairingApi';
import type { CreatorVaultApi, CreatorVaultStatus } from '../services/creatorVaultApi';
import type { DesktopOnboardingApi } from '../services/desktopOnboarding';
import type { HistorySettingsApi } from '../services/historySettingsApi';
import type { MessageApi } from '../services/messageApi';
import type { NlpDependenciesApi } from '../services/nlpDependenciesApi';
import type { TextAnalysisApi } from '../services/textAnalysisApi';
import { createTextAnalysisClient } from '../services/textAnalysisClient';
import type { TextAnalysisReissueApi } from '../services/textAnalysisReissueApi';
import { bridgeTransportStore } from '../store/transportStore';
import { useUserStore } from '../store/userStore';
import { protocolErrorText } from '../utils/statusCopy';
import CreatorDashboardView from '../views/CreatorDashboardView';
import GraphExplorerView from '../views/GraphExplorerView';
import OperatorInboxView from '../views/OperatorInboxView';
import SettingsWithVaultView from '../views/SettingsWithVaultView';
import { WebAuthnAccessView } from '../views/WebAuthnAccessView';

export type StoryWorkspaceName = 'home' | 'dashboard-continuation' | 'analytics' | 'inbox' | 'settings' | 'passkey' | 'graph';
export type StoryJourneyName = 'loading' | 'fresh' | 'syncing' | 'populated';
export type DashboardContinuationState =
  | 'waiting-for-messages'
  | 'allow-message-collection'
  | 'allow-onlyfans-access'
  | 'message-collection-off'
  | 'message-collection-paused'
  | 'add-older-conversations'
  | 'activating-full-analytics'
  | 'full-analytics-unavailable'
  | 'activation-unavailable';

export const storyWorkspaceOptions: readonly { key: StoryWorkspaceName; label: string }[] = [
  { key: 'home', label: 'Dashboard' },
  { key: 'dashboard-continuation', label: 'Dashboard continuation' },
  { key: 'analytics', label: 'Analytics' },
  { key: 'inbox', label: 'Inbox' },
  { key: 'settings', label: 'Settings' },
  { key: 'passkey', label: 'Passkey sign-in' },
  { key: 'graph', label: 'Graph explorer' },
];

export const storyJourneyOptions: readonly { key: StoryJourneyName; label: string }[] = [
  { key: 'loading', label: 'Loading' },
  { key: 'fresh', label: 'Fresh install' },
  { key: 'syncing', label: 'History syncing' },
  { key: 'populated', label: 'Populated' },
];

export const dashboardContinuationOptions: readonly { key: DashboardContinuationState; label: string }[] = [
  { key: 'waiting-for-messages', label: 'Waiting for messages' },
  { key: 'allow-message-collection', label: 'Allow message collection' },
  { key: 'allow-onlyfans-access', label: 'Allow OnlyFans access' },
  { key: 'message-collection-off', label: 'Message collection off' },
  { key: 'message-collection-paused', label: 'Message collection paused' },
  { key: 'add-older-conversations', label: 'Add older conversations' },
  { key: 'activating-full-analytics', label: 'Activating Full analytics' },
  { key: 'full-analytics-unavailable', label: 'Full analytics unavailable' },
  { key: 'activation-unavailable', label: 'Activation unavailable' },
];

const ACCOUNT = 'story-only-account';
const AS_OF = '2026-06-30T12:00:00.000Z';

function metric(value: number | null, partial: boolean, sample = value): AnalyticsMetric {
  return {
    value,
    basis: partial ? 'synced_subset' : 'complete',
    observed_range: { start: '2026-01-04T09:00:00.000Z', end: AS_OF },
    complete_range: partial ? null : { start: '2026-01-04T09:00:00.000Z', end: AS_OF },
    sample_size: sample ?? 0,
    as_of: AS_OF,
    projection_revision: 42,
  };
}

const FANS = [
  ['story-fan-1', 'Riley Morgan', 'Can you send the full set from Tuesday?', 'inbound', 'neutral', 3],
  ['story-fan-2', 'Sam Carter', 'That made my whole week, thank you!', 'inbound', 'positive', 1],
  ['story-fan-3', 'Jordan Blake', 'Sent it just now, let me know what you think.', 'outbound', 'positive', 0],
  ['story-fan-4', 'Alex Kim', 'Still waiting on a reply about the custom request.', 'inbound', 'negative', 2],
  ['story-fan-5', 'Casey Reed', 'Morning! Are you live later?', 'inbound', 'neutral', 0],
] as const;

function conversations(complete: boolean): ConversationSummary[] {
  return FANS.map(([id, name, text, direction, sentiment, unread], index) => {
    const sentAt = new Date(Date.parse(AS_OF) - (index * 47 + 6) * 60_000).toISOString();
    return {
      conversation_id: `${id}-conversation`,
      platform_user_id: id,
      display_name: name,
      unread_count: unread,
      last_message_at: sentAt,
      latest_message: { message_id: `${id}-latest`, text, sent_at: sentAt, direction, sentiment },
      coverage: {
        status: complete ? 'complete' : 'partial',
        boundary: complete ? 'history_start' : null,
        earliest_available_at: '2026-01-04T09:00:00.000Z',
        latest_acquired_at: AS_OF,
        data_as_of: AS_OF,
        reason_code: null,
      },
    };
  });
}

function snapshot(journey: Exclude<StoryJourneyName, 'loading'>): StateSnapshotPayload {
  const fresh = journey === 'fresh';
  const partial = journey === 'syncing';
  const counts = fresh
    ? [0, 0, 0, 0]
    : partial
      ? [86, 3214, 2140, 1074]
      : [248, 18406, 11972, 6434];
  return {
    creator_account_id: ACCOUNT,
    view_revision: 42,
    generated_at: AS_OF,
    catchup_freshness: { status: fresh ? 'never_checked' : partial ? 'checking' : 'current', reason: partial ? 'catch_up' : null,
      uncertain_since: partial ? '2026-06-29T12:00:00.000Z' : null, last_closed_at: fresh || partial ? null : AS_OF, observing_since: fresh ? null : AS_OF,
      gap_epoch: 1, check_id: partial ? '90000000-0000-4000-8000-000000000009' : null, evaluated_at: AS_OF },
    conversations: fresh ? [] : conversations(!partial),
    analytics: {
      total_conversations: metric(counts[0], partial || fresh),
      total_messages: metric(counts[1], partial || fresh),
      inbound_messages: metric(counts[2], partial || fresh, counts[1]),
      outbound_messages: metric(counts[3], partial || fresh, counts[1]),
    },
    coverage: {
      status: fresh ? 'unknown' : partial ? 'partial' : 'complete',
      phase: fresh ? 'not_started' : partial ? 'backfilling' : 'complete',
      generation_id: fresh ? null : '90000000-0000-4000-8000-000000000001',
      as_of: fresh ? null : AS_OF,
      discovered_conversations: fresh ? null : 248,
      complete_conversations: fresh ? 0 : partial ? 86 : 248,
      complete_as_of: partial || fresh ? null : AS_OF,
      reason: null,
    },
    projection: {
      status: 'current',
      canonical_revision: 42,
      projected_revision: 42,
      projected_at: AS_OF,
      reason: null,
    },
    live_freshness: {
      status: fresh ? 'unknown' : 'current',
      last_observed_at: fresh ? null : AS_OF,
      last_committed_at: fresh ? null : AS_OF,
      expires_at: fresh ? null : '2026-06-30T12:02:00.000Z',
      pending_count: fresh ? null : 0,
      reason: null,
    },
  };
}

const connectedAgent: AgentStatePayload = {
  creator_account_id: ACCOUNT,
  status: 'connected',
  agent_installation_id: '90000000-0000-4000-8000-000000000002',
  connection_id: '90000000-0000-4000-8000-000000000003',
  required_config_revision: 'story-r1',
  applied_config_revision: 'story-r1',
  required_history_settings_revision: 1,
  applied_history_settings_revision: 1,
  last_heartbeat_at: AS_OF,
  degraded_reason: null,
  browser: {
    capture: 'active',
    site_access: 'granted',
    history_permission: 'granted',
    legal_review_required: false,
    reported_at: AS_OF,
  },
};

const CONTINUATION_JOURNEY_ID = '90000000-0000-4000-8000-000000000010';
const CONTINUATION_GENERATION = '11111111-1111-4111-8111-111111111111';

function continuationSnapshot(state: DashboardContinuationState): StateSnapshotPayload {
  const base = snapshot('populated');
  const zeroComplete = {
    total_conversations: metric(0, false),
    total_messages: metric(0, false),
    inbound_messages: metric(0, false),
    outbound_messages: metric(0, false),
  };
  const zeroPartial = {
    total_conversations: metric(0, true),
    total_messages: metric(0, true),
    inbound_messages: metric(0, true),
    outbound_messages: metric(0, true),
  };
  const none = metric(null, true);
  switch (state) {
    case 'waiting-for-messages':
      return {
        ...base,
        conversations: [],
        analytics: { total_conversations: none, total_messages: none, inbound_messages: none, outbound_messages: none },
        projection: { status: 'current', canonical_revision: 0, projected_revision: 0, projected_at: null, reason: null },
        coverage: {
          status: 'unknown',
          phase: 'not_started',
          generation_id: null,
          as_of: null,
          discovered_conversations: null,
          complete_conversations: 0,
          complete_as_of: null,
          reason: null,
        },
        catchup_freshness: {
          ...base.catchup_freshness!,
          status: 'never_checked',
          last_closed_at: null,
          observing_since: null,
        },
      };
    case 'add-older-conversations':
      return {
        ...base,
        conversations: [],
        analytics: zeroPartial,
        coverage: {
          status: 'partial',
          phase: 'not_started',
          generation_id: '90000000-0000-4000-8000-000000000001',
          as_of: AS_OF,
          discovered_conversations: null,
          complete_conversations: 0,
          complete_as_of: null,
          reason: null,
        },
        catchup_freshness: {
          ...base.catchup_freshness!,
          status: 'never_checked',
          last_closed_at: null,
          observing_since: null,
        },
      };
    case 'allow-message-collection':
    case 'message-collection-off':
    case 'message-collection-paused':
      return {
        ...base,
        conversations: [],
        analytics: zeroComplete,
        coverage: {
          ...base.coverage,
          discovered_conversations: 0,
          complete_conversations: 0,
        },
      };
    default:
      return base;
  }
}

function continuationDesktop(state: DashboardContinuationState): DesktopSnapshot {
  const ready: DesktopSnapshot = {
    journey_id: CONTINUATION_JOURNEY_ID,
    generation: CONTINUATION_GENERATION,
    revision: 1,
    facts: {},
    local_ready: true,
    full_ready: true,
    next_task: 'complete',
    pending_operations: [],
    analysis_readiness: {
      availability: 'current',
      creator_account_id: ACCOUNT,
      value: {
        schema: 'ofca-analysis-readiness/v1',
        commercial_authority: 'active',
        analysis_admission: 'admitted',
      },
    },
    allowed_actions: [],
  };
  switch (state) {
    case 'allow-message-collection':
    case 'allow-onlyfans-access':
    case 'message-collection-off':
      return { ...ready, allowed_actions: ['browser.access'] };
    case 'activating-full-analytics':
      return {
        ...ready,
        full_ready: false,
        analysis_readiness: {
          availability: 'current',
          creator_account_id: ACCOUNT,
          value: {
            schema: 'ofca-analysis-readiness/v1',
            commercial_authority: 'required',
            analysis_admission: 'blocked',
          },
        },
        decision_status: {
          operation_id: '90000000-0000-4000-8000-000000000021',
          state: 'accepted',
        },
        pending_operations: [{
          operation_id: '90000000-0000-4000-8000-000000000021',
          action: 'activation.review',
          state: 'accepted',
          reason: 'none',
        }],
      };
    case 'full-analytics-unavailable':
      return {
        ...ready,
        full_ready: false,
        analysis_readiness: {
          availability: 'current',
          creator_account_id: ACCOUNT,
          value: {
            schema: 'ofca-analysis-readiness/v1',
            commercial_authority: 'active',
            analysis_admission: 'blocked',
          },
        },
      };
    case 'activation-unavailable':
      return {
        ...ready,
        full_ready: false,
        analysis_readiness: {
          availability: 'current',
          creator_account_id: ACCOUNT,
          value: {
            schema: 'ofca-analysis-readiness/v1',
            commercial_authority: 'required',
            analysis_admission: 'blocked',
          },
        },
        decision_status: {
          operation_id: '90000000-0000-4000-8000-000000000022',
          state: 'unavailable',
        },
        allowed_actions: ['activation.review'],
      };
    default:
      return ready;
  }
}

function publishSystem(history?: string, preparing = true) {
  bridgeTransportStore.setSystem({
    creator_account_id: ACCOUNT,
    processing_mode: preparing ? 'realtime' : 'resyncing',
    readiness: preparing ? 'ready' : 'unavailable',
    updated_at: AS_OF,
    detail: preparing ? null : 'projection_failed',
    ...(history && { storage: { history, vault: bridgeTransportStore.getState().storage?.vault ?? null } }),
  });
}

function seedContinuationStores(state: DashboardContinuationState) {
  useUserStore.getState().actions.setUserRole('creator-ceo');
  bridgeTransportStore.reset();
  bridgeTransportStore.bindAccount(ACCOUNT);
  bridgeTransportStore.acceptSession({
    connection_id: '90000000-0000-4000-8000-000000000004',
    bridge_session_id: '90000000-0000-4000-8000-000000000005',
    creator_account_id: ACCOUNT,
    negotiated_protocol_version: '2',
    server_version: 'story',
  });
  bridgeTransportStore.applySnapshot(continuationSnapshot(state));
  publishSystem();
  const baseBrowser = {
    capture: 'active' as const,
    site_access: 'granted' as const,
    history_permission: 'missing' as const,
    legal_review_required: false,
    reported_at: AS_OF,
  };
  const browser = state === 'allow-message-collection'
    ? { ...baseBrowser, legal_review_required: true }
    : state === 'allow-onlyfans-access'
      ? { ...baseBrowser, site_access: 'needs_approval' as const }
      : state === 'message-collection-off'
        ? { ...baseBrowser, capture: 'off' as const }
        : state === 'message-collection-paused'
          ? { ...baseBrowser, capture: 'paused' as const }
          : baseBrowser;
  bridgeTransportStore.setAgent({ ...connectedAgent, browser });
}

function seedStores(journey: StoryJourneyName) {
  useUserStore.getState().actions.setUserRole('creator-ceo');
  bridgeTransportStore.reset();
  bridgeTransportStore.bindAccount(ACCOUNT);
  if (journey === 'loading') return;
  bridgeTransportStore.acceptSession({
    connection_id: '90000000-0000-4000-8000-000000000004',
    bridge_session_id: '90000000-0000-4000-8000-000000000005',
    creator_account_id: ACCOUNT,
    negotiated_protocol_version: '2',
    server_version: 'story',
  });
  bridgeTransportStore.applySnapshot(snapshot(journey));
  publishSystem();
  if (journey !== 'fresh') bridgeTransportStore.setAgent(connectedAgent);
}

function historySettings(journey: StoryJourneyName): HistorySettings {
  const on = journey === 'syncing' || journey === 'populated';
  return {
    creator_account_id: ACCOUNT,
    settings_revision: 1,
    consent_policy_version: 'history-consent-v1',
    consent_revision: on ? 'story-consent' : null,
    authorized_platform_creator_id: on ? 'story-creator' : null,
    desired_state: on ? 'running' : 'not_started',
    effective_state: on ? 'running' : 'not_applied',
    effective_config_revision: on ? 'story-r1' : null,
    recent_window_days: 30,
    page_size: 50,
    pages_per_wake: 5,
    request_interval_ms: 1000,
    retry_limit: 3,
    updated_at: AS_OF,
  };
}

function historyApi(journey: StoryJourneyName): HistorySettingsApi {
  const settings = historySettings(journey);
  return {
    get: async () => journey === 'loading' ? new Promise(() => {}) : settings,
    update: async () => ({ ...settings, desired_state: 'running', effective_state: 'running' }),
    revoke: async () => ({ ...settings, desired_state: 'revoked', effective_state: 'revoked' }),
  };
}

function pin(): CompanionPairingStatus {
  return {
    pairing_id: 'S'.repeat(43),
    creator_account_id: ACCOUNT,
    generation: 1,
    version: 3,
    state: 'admitted',
    expires_at: '2026-06-30T12:10:00.000Z',
    comparison_code: null,
    agent_identity_thumbprint: 'T'.repeat(43),
  };
}

function pairingApi(journey: StoryJourneyName): CompanionPairingApi {
  const pins = journey === 'fresh' ? [] : [pin()];
  const open = {
    ...pin(),
    state: 'open' as const,
    version: 0,
    comparison_code: null,
    agent_identity_thumbprint: null,
  };
  const awaiting = {
    ...open,
    state: 'awaiting_confirmation' as const,
    version: 1,
    comparison_code: '482731',
    agent_identity_thumbprint: 'T'.repeat(43),
  };
  let revision = 0;
  // Brain pushes a change notice once the extension answers the window.
  const announce = () => bridgeTransportStore.setCompanion({
    creator_account_id: ACCOUNT, revision: (revision += 1), changed_at: new Date().toISOString(),
  });
  return {
    pins: async () => journey === 'loading' ? new Promise(() => {}) : pins,
    open: async () => {
      setTimeout(announce, 0);
      return open;
    },
    get: async () => awaiting,
    change: async (_pairingId, action) => {
      if (action === 'confirm') bridgeTransportStore.setAgent(connectedAgent);
      return action === 'confirm'
        ? { ...awaiting, state: 'confirmed' as const, version: 2 }
        : { ...open, state: 'cancelled' as const, version: 2 };
    },
    confirmVerified: async () => {
      bridgeTransportStore.setAgent(connectedAgent);
      return { ...awaiting, state: 'confirmed' as const, version: 2 };
    },
    revoke: async () => ({ ...pin(), state: 'revoked' as const }),
  };
}

function activationReadiness(journey: StoryJourneyName) {
  const active = journey === 'populated';
  return { schema: 'ofca-analysis-readiness/v1' as const,
    commercial_authority: active ? 'active' as const : 'required' as const,
    analysis_admission: active ? 'admitted' as const : 'blocked' as const };
}
function activationApi(): CapabilityLicenseApi {
  return { redeem: async () => ({ state: 'checking' }) };
}

function vaultApi(journey: StoryJourneyName): CreatorVaultApi {
  const status: CreatorVaultStatus = {
    creator_account_id: ACCOUNT,
    policy: journey === 'populated'
      ? { enabled: true, policy_type: 'finite', finite_horizon_days: 365, shared: true, working_days: 90, oldest_message_at: '2026-03-15T10:00:00Z', revision: 2 }
      : { enabled: false, policy_type: 'disabled', finite_horizon_days: null, shared: false, working_days: 90, oldest_message_at: null, revision: 0 },
    capabilities: {
      finite_retention: true,
      indefinite_retention: true,
      deletion_scopes: ['all'],
      export: true,
    },
  };
  return {
    get: async () => journey === 'loading' ? new Promise(() => {}) : status,
    command: async (command) => ({
      action: command.action,
      status,
      deletion_revision: 1,
      deletion_operation: null,
    }),
    exportDocument: async () => {
      throw new Error('Export is not available in the story harness.');
    },
  };
}

const storyMessageApi: MessageApi = {
  async getPage({ conversationId }): Promise<MessagePageResponse> {
    const fan = FANS.find(([id]) => `${id}-conversation` === conversationId) ?? FANS[0];
    const showNotice = new URLSearchParams(location.search).get('state') === 'stored-version-kept';
    const base = Date.parse(AS_OF);
    const lines: Array<['inbound' | 'outbound', string]> = [
      ['inbound', 'Hey! Loved the post from this morning.'],
      ['outbound', 'Thank you so much, glad you liked it!'],
      ['inbound', 'Any chance of a longer version this week?'],
      ['outbound', 'Working on it now, should be ready by Friday.'],
      [fan[3], fan[2]],
    ];
    return {
      creator_account_id: ACCOUNT,
      conversation_id: conversationId,
      projection_generation: 'story-generation',
      read_revision: 42,
      generated_at: AS_OF,
      items: lines.map(([direction, text], index) => ({
        message_id: `${conversationId}-${index}`,
        text,
        sent_at: new Date(base - (lines.length - index) * 9 * 60_000).toISOString(),
        direction,
        sentiment: index === lines.length - 1 ? fan[4] : 'neutral',
        ...(showNotice && index === (fan === FANS[1] ? 3 : 2) && { stored_version_kept: true }),
      })),
      older_cursor: null,
      has_older_stored_items: false,
      conversation_coverage: conversations(true)[0].coverage,
      projection: snapshot('populated').projection,
    };
  },
};

/** Rejects like a closed browser passkey prompt, so the failure state is reachable. */
const storyPasskeyApi: WebAuthnApi = {
  enroll: async () => {
    throw Object.assign(new Error('Story passkey prompt closed.'), { name: 'NotAllowedError' });
  },
  login: async () => {
    throw Object.assign(new Error('Story passkey prompt closed.'), { name: 'NotAllowedError' });
  },
};

const signedOutApi: WebAuthnApi = {
  ...storyPasskeyApi, state: async () => ({ enrolled: true, authenticated: false, csrf_token: null }),
};

const WORKSPACE_PATHS: Record<Exclude<StoryWorkspaceName, 'passkey'>, string> = {
  home: '/',
  'dashboard-continuation': '/',
  analytics: '/analytics',
  inbox: '/inbox',
  settings: '/settings',
  graph: '/graph-explorer',
};

function textAnalysisApi(journey: StoryJourneyName, configured: boolean): NlpDependenciesApi {
  return {
    get: async () => journey === 'loading' ? new Promise(() => {}) : ({
      configured, profiles: [], available_profiles: [], failure: null,
      resume_granularity: 'verified_files_current_file_restarts', acquisitions: [], selected: null,
    }),
    command: async () => { throw new Error('Text analysis is unavailable.'); },
  };
}

// The story account hasn't turned on text processing and has no retained requests.
function processingApi(): TextAnalysisApi {
  const unavailable = async (): Promise<never> => { throw new Error('Text processing is unavailable in the story.'); };
  return {
    current: async () => ({ current: { installation_id: 'story-installation', creator_account_id: ACCOUNT, principal_id: 'story-principal',
      mode_version: 0, enrollment_id: null, state: 'retired', capsule_available: false }, profile: null }),
    retainedList: async () => ({ items: [], next_after: null }),
    savedList: async () => ({ items: [], next_after: null }),
    commandReceipt: async () => null, outcome: async () => null, retained: async () => null,
    command: unavailable, prepare: unavailable, confirm: unavailable, saved: unavailable, retain: unavailable, evidence: unavailable,
  };
}

// No licence recovery is under way on the story installation.
function reissueApi(): TextAnalysisReissueApi {
  const unavailable = async (): Promise<never> => { throw new Error('Licence recovery is unavailable in the story.'); };
  return { status: async () => ({ current: null }), begin: unavailable, resume: unavailable, openBrowser: unavailable };
}

function createDriver(journey: StoryJourneyName, continuation?: DashboardContinuationState, workspace?: StoryWorkspaceName) {
  let currentJourney = continuation ? 'fresh' as StoryJourneyName : journey;
  const initialSnapshot: DesktopSnapshot = continuation
    ? continuationDesktop(continuation)
    : {
      journey_id: null, generation: '11111111-1111-4111-8111-111111111111', revision: 0, facts: {},
      local_ready: true, full_ready: journey === 'populated', next_task: 'ready', pending_operations: [],
      analysis_readiness: journey === 'loading' ? { availability: 'unknown', creator_account_id: ACCOUNT, value: null }
        : { availability: 'current', creator_account_id: ACCOUNT, value: { schema: 'ofca-analysis-readiness/v1',
          commercial_authority: journey === 'populated' ? 'active' : 'required',
          analysis_admission: journey === 'populated' ? 'admitted' : 'blocked' } },
      // The fresh Home case represents browser setup before commercial admission.
      // Settings retains its independently admitted activation fixture.
      allowed_actions: journey === 'populated' || workspace === 'home' && journey === 'fresh' ? [] : ['activation.review'],
    };
  let desktop: DesktopState = { connected: continuation ? true : journey !== 'loading', pending: null, error: null, snapshot: initialSnapshot };
  const desktopListeners = new Set<() => void>();
  const publishDesktop = (connected = desktop.connected) => {
    desktop = { ...desktop, connected, snapshot: desktop.snapshot && { ...desktop.snapshot, revision: desktop.snapshot.revision + 1 } };
    for (const listener of desktopListeners) listener();
  };
  let desktopActionError: string | null = null;
  const desktopActions: Array<{ action: string; provider?: string }> = [];
  const accepted = { state: 'accepted' as const, operationId: null, reason: null };
  const onboarding: DesktopOnboardingApi = { getState: () => desktop, subscribe: listener => {
    desktopListeners.add(listener); return () => { desktopListeners.delete(listener); };
  },
    begin: async (action, options) => {
      desktopActions.push({ action, ...options });
      if (desktopActionError) throw new Error(desktopActionError);
      return accepted;
    }, reconcile: async () => accepted, openBrowser: async () => accepted };
  let hold = new URLSearchParams(location.search).has('transitions');
  let readinessHeld = hold;
  const initialDesktop = desktop.snapshot!;
  if (readinessHeld || (!continuation && journey === 'loading')) desktop = { ...desktop, snapshot: null };
  function receiveReadiness(value: unknown, error = false) {
    readinessHeld = false;
    const readiness = { availability: 'current' as const, creator_account_id: ACCOUNT, value };
    // Use the production closed validator, including its disclosure rules.
    const valid = !error && validateDocument({ profile: 'desktop-onboarding.v2', kind: 'snapshot',
      ...initialDesktop, facts: Object.fromEntries(['browser_access', 'installation', 'account', 'configuration', 'enrollment', 'pairing', 'activation', 'analysis'].map(key => [key, 'verified'])),
      next_task: 'complete', expires_at: 4102444800, scope_digest: 'a'.repeat(64), reason: 'none', analysis_readiness: readiness });
    desktop = { ...desktop, error: valid ? null : 'invalid_snapshot', snapshot: {
      ...(desktop.snapshot ?? initialDesktop), analysis_readiness: valid ? readiness as DesktopSnapshot['analysis_readiness']
        : { availability: 'unknown', creator_account_id: ACCOUNT, value: null } } };
    publishDesktop(valid);
  }

  const pending = new Map<string, Array<{ resolve: (value: unknown) => void; reject: (error: Error) => void; run: () => unknown }>>();
  function wrap<T extends object>(name: string, factory: () => T): T {
    return Object.fromEntries(Object.keys(factory()).map((key) => [key, (...args: unknown[]) => {
      const run = () => (factory()[key as keyof T] as (...args: unknown[]) => unknown)(...args);
      if (!hold) return run();
      return new Promise((resolve, reject) => {
        const id = `${name}.${key}`;
        pending.set(id, [...(pending.get(id) ?? []), { resolve, reject, run }]);
      });
    }])) as T;
  }
  // Text analysis appears only on installs that offer it, so a capture opts in with this flag.
  const textAnalysis = new URLSearchParams(location.search).has('text-analysis');
  const nlp = wrap('nlp', () => textAnalysisApi(currentJourney, textAnalysis));
  let nlpStatus: ReturnType<NlpDependenciesApi['get']> | undefined;
  const apis = {
    nlp: { ...nlp, get: (signal?: AbortSignal) => nlpStatus ??= nlp.get(signal),
      watch: (_account: string, receive: (status: Awaited<ReturnType<NlpDependenciesApi['get']>>) => void, fail: (cause: unknown) => void) => {
        let active = true;
        void (nlpStatus ??= nlp.get()).then(value => { if (active) receive(value); }, cause => { if (active) fail(cause); });
        return () => { active = false; };
      } },
    // An installation that offers text analysis also answers its processing and recovery reads.
    processing: textAnalysis ? createTextAnalysisClient(processingApi()) : undefined,
    reissue: textAnalysis ? reissueApi() : undefined,
    activation: wrap('activation', () => activationApi()),
    history: wrap('history', () => historyApi(currentJourney)),
    pairing: wrap('pairing', () => pairingApi(currentJourney)),
    vault: wrap('vault', () => vaultApi(currentJourney)),
    message: wrap('message', () => storyMessageApi),
    passkey: wrap('passkey', () => storyPasskeyApi),
    browser: wrap('browser', () => ({ setCapture: async () => 'delivered' as const, open: async () => 'delivered' as const })),
  };
  return { apis, onboarding, pending: () => [...pending.keys(), ...(readinessHeld && desktopListeners.size ? ['onboarding.readiness'] : [])],
    desktopActions: () => desktopActions,
    desktopActionError: (message: string | null) => { desktopActionError = message; },
    desktopSnapshot: (patch: Partial<DesktopSnapshot>) => {
      if (desktop.snapshot) desktop = { ...desktop, snapshot: { ...desktop.snapshot, ...patch } };
      publishDesktop();
    },
    sample: () => snapshot('populated'),
    messageSample: (conversationId: string) => storyMessageApi.getPage({ conversationId, limit: 50 }),
    messagePage: bridgeTransportStore.applyMessagePage,
    beginMessagePage: bridgeTransportStore.beginMessagePage,
    resetMessagePage: (conversationId: string) => {
      bridgeTransportStore.clearMessagePage(conversationId);
      bridgeTransportStore.beginMessagePage(conversationId);
    },
    failMessagePage: bridgeTransportStore.failMessagePage,
    apiSample: async (key: 'history' | 'vault' | 'pairing' | 'activation') => key === 'history' ? historySettings('populated')
      : key === 'vault' ? vaultApi('populated').get() : key === 'pairing' ? pin() : activationReadiness('populated'),
    agentSample: () => connectedAgent,
    state: bridgeTransportStore.getState,
    protocolError: bridgeTransportStore.setProtocolError,
    reconnect: () => { seedStores('populated'); publishDesktop(true); },
    disconnected: () => { bridgeTransportStore.markDisconnected(); publishDesktop(false); },
    companion: bridgeTransportStore.setCompanion,
    presence: bridgeTransportStore.setPresence,
    delta: bridgeTransportStore.applyDelta,
    resync: bridgeTransportStore.beginResync,
    browser(overrides: Partial<NonNullable<AgentStatePayload['browser']>> | null) {
      bridgeTransportStore.setAgent({ ...connectedAgent, browser: overrides === null ? null : { ...connectedAgent.browser!, ...overrides } });
    },
    analytics: (key: StoryAnalyticsStateKey) => { void key; },
    refreshReadiness() {
      readinessHeld = hold;
      if (hold) desktop = { ...desktop, snapshot: null, error: null };
      publishDesktop();
    },
    refresh: () => {},
    resetSettings(): void { throw new Error('Settings fixture is not mounted.'); },
    resolve(key: string, value: unknown) {
      if (key === 'onboarding.readiness') { receiveReadiness(value); return; }
      const requests = pending.get(key) ?? [];
      pending.delete(key);
      for (const request of requests) request.resolve(value);
    },
    reject(key: string, name: string) {
      if (key === 'onboarding.readiness') { receiveReadiness(null, true); return; }
      const requests = pending.get(key) ?? [];
      pending.delete(key);
      for (const request of requests) request.reject(Object.assign(new Error('Fixture request failed'), { name }));
    },
    snapshot(next: Exclude<StoryJourneyName, 'loading'>, patch?: Partial<StateSnapshotPayload>) { currentJourney = next; bridgeTransportStore.applySnapshot({ ...snapshot(next), ...patch }); },
    connection: (state: Parameters<typeof bridgeTransportStore.setConnection>[0]) => {
      bridgeTransportStore.setConnection(state); publishDesktop(state === 'connected');
    },
    agent: bridgeTransportStore.setAgent,
    historyCommit: (revision: number) => publishSystem(String(revision)),
    /** What the program publishes while it can and can’t prepare the inbox. */
    preparation: (works: boolean) => publishSystem(undefined, works),
    projection(status: 'current' | 'pending' | 'unavailable' | 'degraded', reason: string | null = null) {
      bridgeTransportStore.applySnapshot({ ...snapshot('populated'), projection: { ...snapshot('populated').projection, status, reason } });
    },
    async release(key: string, next: Exclude<StoryJourneyName, 'loading'> = 'populated', patch?: Record<string, unknown>, error?: string) {
      currentJourney = next;
      if (key === 'onboarding.readiness') { receiveReadiness({ ...activationReadiness(next), ...patch }, Boolean(error)); return 1; }
      const requests = pending.get(key) ?? [];
      pending.delete(key);
      for (const request of requests) {
        if (error) request.reject(new Error(error));
        else request.resolve(patch ? { ...await request.run() as object, ...patch } : await request.run());
      }
      return requests.length;
    },
    hold(value: boolean) { hold = value; },
  };
}

declare global { interface Window { __workspaceFixture?: ReturnType<typeof createDriver> } }

export function StoryWorkspace({
  analyticsState = storyAnalyticsState('model'),
  continuation,
  journey,
  workspace, subjects,
}: {
  subjects?: boolean;
  analyticsState?: AnalyticsReadState;
  continuation?: DashboardContinuationState;
  journey: StoryJourneyName;
  workspace: StoryWorkspaceName;
}) {
  const [analysis, setAnalysis] = useState(analyticsState.status === 'renewing' ? storyAnalyticsState('model') : analyticsState);
  useEffect(() => {
    if (analyticsState.status === 'renewing') void document.fonts.ready.then(() => setAnalysis(analyticsState));
  }, [analyticsState]);
  const [revision, setRevision] = useState(0);
  const [settingsRevision, setSettingsRevision] = useState(0);
  const [driver] = useState(() => {
    if (continuation || workspace === 'dashboard-continuation') {
      const target = continuation ?? 'waiting-for-messages';
      seedContinuationStores(target);
      return createDriver(journey, target);
    }
    seedStores(workspace === 'analytics' ? 'populated' : journey);
    if (workspace === 'inbox' && journey === 'fresh') {
      bridgeTransportStore.setAgent({ ...connectedAgent, status: 'disconnected', connection_id: null, browser: null });
    }
    return createDriver(journey, undefined, workspace);
  });
  useEffect(() => {
    driver.analytics = (key) => setAnalysis(storyAnalyticsState(key));
    driver.refresh = () => { driver.refreshReadiness(); setRevision((value) => value + 1); };
    driver.resetSettings = () => setSettingsRevision((value) => value + 1);
    window.__workspaceFixture = driver;
    return () => { delete window.__workspaceFixture; };
  }, [driver]);
  const apis = useMemo(() => {
    void revision;
    return { activation: { ...driver.apis.activation }, history: { ...driver.apis.history }, pairing: { ...driver.apis.pairing }, vault: { ...driver.apis.vault } };
  }, [driver, revision]);
  const error = useSyncExternalStore(bridgeTransportStore.subscribe, () => bridgeTransportStore.getState().protocolError);
  if (error?.fatal && error.code === 'unauthorized') {
    return <WebAuthnAccessView api={signedOutApi} sessionNotice={protocolErrorText(error)} onAuthenticated={() => undefined} />;
  }
  if (workspace === 'passkey') {
    return <WebAuthnAccessView api={driver.apis.passkey} onAuthenticated={() => undefined} />;
  }
  return (
    <MemoryRouter initialEntries={[WORKSPACE_PATHS[workspace]]}>
      <Routes>
        <Route element={<AppShell />}>
          <Route
            index
            element={(
              <CreatorDashboardView
                activationApi={apis.activation}
                browserApi={driver.apis.browser}
                historyApi={apis.history}
                onboardingApi={driver.onboarding}
              />
            )}
          />
          <Route path="graph-explorer" element={<GraphExplorerView />} />
          <Route
            path="analytics"
            element={(
              <AnalyticsPresentation
                state={analysis}
                dateRange={lastMonth}
                onDateRangeChange={() => undefined}
                diskFull={analysis === storyDiskFullState}
              />
            )}
          />
          <Route path="inbox" element={<OperatorInboxView recurringWorkspace={subjects || undefined} messageApi={driver.apis.message} />} />
          <Route
            path="settings"
            element={(
              <SettingsWithVaultView
                key={settingsRevision}
                activationApi={apis.activation}
                historyApi={apis.history}
                pairingApi={apis.pairing}
                vaultApi={apis.vault}
                browserApi={driver.apis.browser}
                onboardingApi={driver.onboarding}
                nlpApi={driver.apis.nlp}
                textAnalysisClient={driver.apis.processing}
                textAnalysisReissueApi={driver.apis.reissue}
              />
            )}
          />
        </Route>
      </Routes>
    </MemoryRouter>
  );
}
