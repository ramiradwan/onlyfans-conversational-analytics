// Browser-test adapter serialized into the page by the capture and Playwright suites.
export function installSurfaceFixture(input) {
  const state = structuredClone(input), calls = [], ports = new Set();
  if (state.persistReview) Object.assign(state, JSON.parse(sessionStorage.getItem('fixture-review') ?? '{}'));
  function saveReview() {
    if (state.persistReview) {
      const { terms, risk, agreement, choice, mode, draft, fullIntent, generation } = state;
      sessionStorage.setItem('fixture-review', JSON.stringify({ terms, risk, agreement, choice, mode, draft, fullIntent, generation }));
    }
  }
  const journey = '11111111-1111-4111-8111-111111111111';
  let draftScope = { scope_id: '22222222-2222-4222-8222-222222222222', disclosure_bundle_id: 'a'.repeat(64) };
  const emptyDraft = () => ({ terms_checked: false, risk_checked: false, choice: null });
  state.draft ??= emptyDraft();
  state.generation ??= 1;
  const workspaceRecord = () => ({ journey_id: journey, version: 1, route: 'extension', draft_scope: draftScope, draft: structuredClone(state.draft) });
  const workspaceSnapshot = () => ({ record: workspaceRecord(), generation: state.generation,
    desktop_adopted: state.adopted === true,
    full_review_intent: state.fullIntent ? { request_id: '33333333-3333-4333-8333-333333333333', journey_id: journey, draft_scope: draftScope } : null,
    browser_task: state.browserTask ? { task, draft_scope: draftScope } : null });
  const task = { journey_id: journey, task_id: '12345678-1234-4234-8234-123456789abc',
    operation_id: '44444444-4444-4444-8444-444444444444', purpose: 'browser.access', source_revision: 1,
    scope_digest: 'e'.repeat(64), state: 'pending', admission_generation: '12345678-1234-4234-8234-abcdef012345', expires_at: Math.floor(Date.now() / 1000) + 300 };
  const event = () => { const listeners = new Set(); return { addListener: (fn) => listeners.add(fn),
    removeListener: (fn) => listeners.delete(fn), emit: (...values) => { for (const fn of listeners) fn(...values); } }; };
  const storageChanged = event(), sessionValues = structuredClone(input.sessionValues ?? {});
  const session = {
    async get(keys) {
      if (keys == null) return structuredClone(sessionValues);
      const defaults = typeof keys === 'object' && !Array.isArray(keys) ? keys : {};
      const names = typeof keys === 'string' ? [keys] : Array.isArray(keys) ? keys : Object.keys(keys);
      return Object.fromEntries(names.filter((key) => key in sessionValues || key in defaults)
        .map((key) => [key, structuredClone(key in sessionValues ? sessionValues[key] : defaults[key])]));
    },
    async set(values) {
      const changes = {};
      for (const [key, value] of Object.entries(values)) {
        changes[key] = { oldValue: sessionValues[key], newValue: structuredClone(value) };
        sessionValues[key] = structuredClone(value);
      }
      storageChanged.emit(changes, 'session');
    },
    async remove(keys) {
      const changes = {};
      for (const key of typeof keys === 'string' ? [keys] : keys) if (key in sessionValues) {
        changes[key] = { oldValue: sessionValues[key] }; delete sessionValues[key];
      }
      storageChanged.emit(changes, 'session');
    },
  };
  const pairState = () => ({ state: state.pairing ?? (state.paired ? 'paired' : 'unpaired'),
    comparison_code: state.pairing === 'compare' && state.surface === 'setup' ? '483217' : null,
    owns_attempt: state.surface === 'setup' && !state.otherPairingOwner && !state.desktopAttempt
      && ['pairing', 'compare'].includes(state.pairing),
    desktop_attempt: state.desktopAttempt === true, desktop_control: state.desktopControl === true });
  const status = () => ({ consent: { mode: state.mode, resume_mode: state.resume ?? (state.mode === 'paused' ? 'preview' : null), consent_epoch: 'fixture-epoch',
    authorization_event_id: state.authorizationEventId ?? null },
    capture_control_owner: state.pairing === 'unavailable' || state.portUnavailable ? 'unknown' : state.desktopControl ? 'desktop' : 'offline',
    brain_reachable: state.reachable === true,
    phase: state.phase ?? (state.mode === 'full' ? (state.paired ? 'full' : 'identity') : state.mode),
    reload_required: state.reload === true, onlyfans_permission: state.phase !== 'permission_required' && state.permissionGranted !== false,
    local_service_permission: state.localPermissionGranted !== false, history_permission: state.historyPermission === true,
    history_choice_revision: state.historyChoice ?? null, history_disabled: state.historyDisabled === true,
    observer: state.observer ?? { attachment: 'ready', closed: false, account: state.pairing === 'setup_incomplete' ? 'missing' : 'known' },
    preview: state.preview ?? { message_observations: 128, chat_observations: 24, inbound_observations: 80, outbound_observations: 48 },
    delivery: { transport_state: state.transport ?? (state.paired ? 'authenticated' : 'disconnected'), browser_tab_sleeping: state.sleeping === true,
      pending_entries: 0, capture_drop_counts: {}, ...state.delivery } });
  const legal = () => ({ configured: state.configured !== false, consent_mode: state.mode,
    requires_reauthorization: state.reauthorization === true,
    bindings: { public_origin: 'https://legal.example.test', instruments: {
      terms_of_service: { public_url: '/terms' }, risk_disclosure: { public_url: '/risk' }, extension_privacy_notice: { public_url: '/privacy' } } },
    flow: { transaction_id: state.transactionId ?? '55555555-5555-4555-8555-555555555555',
      terms_event_id: !state.agreement || state.accepted || state.terms ? 'fixture-terms' : null,
      risk_event_id: !state.agreement || state.accepted || state.risk ? 'fixture-risk' : null,
      completed_event_id: state.completedEventId ?? null,
      stage: state.agreement ? 'pre_mode' : 'mode_selection' } });
  window.__surfaceFixture = { state, calls, change(next, replace = false) {
    const previousBrowserTask = state.browserTask;
    if (replace) for (const key of Object.keys(state)) delete state[key];
    Object.assign(state, next);
    state.draft ??= emptyDraft();
    state.generation ??= 1;
    if (next.draftScope) {
      draftScope = next.draftScope;
      state.draft = emptyDraft(); state.fullIntent = false; state.generation++;
      storageChanged.emit({ onboarding_workspace_state_v3: { newValue: { record: workspaceRecord() } } }, 'local');
    }
    for (const port of ports) port.onMessage.emit(pairState());
    window.chrome.storage.onChanged.emit({ fixture: { newValue: true } }, 'local');
    if ('browserTask' in next || (replace && previousBrowserTask)) {
      storageChanged.emit({ browser_task_entry_v1: { oldValue: previousBrowserTask, newValue: state.browserTask } }, 'session');
    }
  } };
  window.chrome = {
    runtime: { id: 'fixture', getURL: (name) => `${location.origin}/${name}`, getManifest: () => ({ version: '2.0.3' }),
      async sendMessage(message) {
        calls.push(structuredClone(message));
        if (state.runtimeUnavailable) throw new Error('fixture_runtime_unavailable');
        if (state.initialRequestHold === message.type) {
          await new Promise((resolve) => { window.__releaseInitialRequest = () => {
            delete state.initialRequestHold; delete window.__releaseInitialRequest; resolve();
          }; });
        }
        if (message.type === 'ofca.ui.history-choice') return { ok: true, result: { revision: state.historyChoice ?? null } };
        if (state.deletePending && message.type === 'ofca.ui.snapshot') return { ok: false, code: 'delete_incomplete' };
        if (message.type === 'ofca.ui.snapshot') return { ok: true, result: { status: status(), legal: legal() } };
        if (message.type === 'ofca.ui.status') return { ok: true, status: status() };
        if (message.type === 'ofca.legal-activation.status') return { ok: true, result: legal() };
        if (message.type === 'ofca.workspace.v1') {
          if (message.action === 'snapshot') {
            if (state.holdWorkspaceRead) await new Promise((resolve) => {
              window.__releaseWorkspaceRead = () => {
                delete state.holdWorkspaceRead;
                delete window.__releaseWorkspaceRead;
                resolve();
              };
            });
            return { ok: true, result: workspaceSnapshot() };
          }
          if (message.action === 'save_draft') {
            if (message.scope_id !== draftScope.scope_id || message.generation !== state.generation) return { ok: false };
            state.draft = structuredClone(message.draft);
            state.generation++;
            if (message.requested !== undefined) state.fullIntent = message.requested;
            saveReview();
            return { ok: true, result: workspaceSnapshot() };
          }
          if (message.action === 'dismiss_browser_task') {
            if (state.browserTask) {
              state.browserTask = false;
              storageChanged.emit({ browser_task_entry_v1: { oldValue: { task, draft_scope: draftScope } } }, 'session');
            }
            return { ok: true, result: { dismissed: true } };
          }
          if (message.action === 'prepare_launch') return { ok: true, result: { journey_id: journey, app_link: `ofca://onboarding/?journey=${journey}` } };
          throw Error('unknown_fixture_workspace_action');
        }
        if (message.type === 'ofca.legal-activation.accept-terms') state.terms = true;
        else if (message.type === 'ofca.legal-activation.acknowledge-risk') state.risk = true;
        else if (message.type === 'ofca.legal-activation.activate-software') {
          if (!legal().flow.terms_event_id || !legal().flow.risk_event_id || state.validationRejected) return { ok: false };
          state.agreement = false; state.choice = true;
        }
        else if (message.type === 'ofca.legal-activation.choose-mode') {
          state.mode = message.mode;
          state.choice = false;
          const previousReceipt = state.authorizationEventId;
          const receipt = `fixture-${message.mode}-receipt`;
          state.authorizationEventId = state.modeReceipt === 'missing' ? null
            : state.modeReceipt === 'previous' ? previousReceipt : receipt;
          state.completedEventId = state.modeReceipt === 'mismatched' ? 'fixture-other-receipt'
            : state.modeReceipt === 'previous' ? previousReceipt : receipt;
          if (state.modeReceipt === 'needs-review') state.reauthorization = true;
        }
        else if (message.type === 'ofca.ui.transition') {
          if (message.mode === 'pause' && ['preview', 'full'].includes(state.mode)) {
            state.resume = state.mode; state.mode = 'paused';
          } else if (message.mode === 'resume' && state.mode === 'paused' && state.resume) {
            state.mode = state.resume; state.resume = null;
          } else if (message.mode === 'revoked') {
            state.mode = 'revoked'; state.phase = 'revoked'; state.resume = null; state.permissionGranted = false; state.historyPermission = false;
          }
          else if (state.phase === 'permission_required' && state.permissionGranted && message.mode === state.mode) {
            delete state.phase;
          }
          else return { ok: false, code: 'transition_rejected' };
        }
        else if (message.type === 'ofca.ui.delete-local-data') {
          if (state.deleteFailed) { state.deletePending = true; return { ok: false, code: 'delete_failed' }; }
          if (message.retry && !state.deletePending) return { ok: false, code: 'delete_not_pending' };
          Object.assign(state, { deletePending: false, mode: 'off', phase: 'off', paired: false, resume: null,
            permissionGranted: false, historyPermission: false, historyChoice: null, preview: {} });
        }
        else if (message.type === 'ofca.ui.clear-preview') state.preview = {};
        else if (message.type === 'ofca.ui.reload-tabs') state.reload = false;
        saveReview();
        if (state.lostResponse === message.type) { delete state.lostResponse; throw Error('fixture_response_lost'); }
        return { ok: true, status: status() };
      },
      connect() {
        if (state.portUnavailable) throw Error('Fixture port unavailable');
        const port = { onMessage: event(), onDisconnect: event(),
          postMessage(message) {
            if (message.type === 'readiness.v1') {
              if (!state.checking) queueMicrotask(() => port.onMessage.emit({ type: 'analysis_readiness.v1', request_id: message.request_id,
                commercial_authority: state.commercial ?? 'active', analysis_admission: state.ready ? 'admitted' : 'blocked' }));
              return;
            }
            if (message.type === 'pair') { calls.push(message); state.pairing = 'compare'; }
            if (message.type === 'cancel') { calls.push(message); state.pairing = 'unpaired'; }
            if (message.type === 'forget') { state.paired = false; state.pairing = 'unpaired';
              queueMicrotask(() => port.onMessage.emit({ type: 'pairing_command_result', command: 'forget', ok: true })); }
            queueMicrotask(() => port.onMessage.emit(pairState()));
          },
          disconnect() { ports.delete(port); port.onDisconnect.emit(); },
        }; ports.add(port); queueMicrotask(() => port.onMessage.emit(pairState())); return port;
      } },
    permissions: { request: async (request) => {
      calls.push({ type: 'permission', request, userGesture: navigator.userActivation.isActive });
      if (state.holdPermission) await new Promise((resolve) => { window.__releasePermission = resolve; });
      if (state.permissionOutcome === 'dismissed' || state.permissionOutcome === 'denied'
        || (state.permissionGranted === false && state.permissionOutcome !== 'granted')) return false;
      state.permissionGranted = true;
      if (request.permissions?.includes('webRequest')) state.historyPermission = true;
      return true;
    } },
    tabs: { create: async (value) => { calls.push({ type: 'tab', ...value }); return { id: 2 }; } },
    windows: {
      getCurrent: async () => ({ id: 12, type: state.handoffPopup ? 'popup' : 'normal' }),
      remove: async (id) => { calls.push({ type: 'close-window', id }); },
    },
    storage: { session, onChanged: storageChanged },
  };
  const originalFetch = window.fetch;
  window.fetch = (url, options) => String(url).endsWith('/extension-config.json')
    ? Promise.resolve({ json: async () => ({ schema: 'ofca-extension-config/v1', dashboard_url: 'http://bridge.localhost:17871/', history_settings_url: 'http://bridge.localhost:17871/settings',
      support_channels: state.supportChannels }) })
    : originalFetch(url, options);
  window.WebSocket = class { constructor() { queueMicrotask(() => state.reachable ? this.onopen?.() : this.onerror?.()); } close() {} };
}
