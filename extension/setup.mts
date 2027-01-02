import {
  OBSERVER_REOPEN_TYPE,
  WORKSPACE_MESSAGE_TYPE,
  WORKSPACE_STATE_KEY,
  LEGAL_ACCEPT_TERMS_MESSAGE_TYPE,
  LEGAL_ACKNOWLEDGE_RISK_MESSAGE_TYPE,
  LEGAL_ACTIVATE_SOFTWARE_MESSAGE_TYPE,
  LEGAL_CHOOSE_MODE_MESSAGE_TYPE,
  BROWSER_TASK_ENTRY_KEY,
  BROWSER_TASK_ADOPTION_KEY,
} from './contracts/browser.mts';
import { FULL_REVIEW_INTENT_KEY } from './runtime/onboarding-full-intent.mts';
import type { ActiveMode } from './runtime/consent-state.mts';
import { createSurfaceClient, openSurface, send, secureExternalUrl, NoticeError } from './ui/surface-client.mts';
import { hasModeAccess, manualPairingAction, canControlCapture } from './ui/presentation.mts';
import { dialog, element, input, createPageActions } from './ui/dom.mts';
import { requestAnalyticsAccess, transition, restoreAccess } from './ui/actions.mts';
import { openCreatorAccount } from './runtime/creator-navigation.mts';
import { createDesktopLaunch } from './ui/desktop-launch.mts';
import { createSetupWorkspace, readSnapshot, sameAdmission } from './ui/setup-choice.mts';
import {
  acknowledgments, beginValidation, confirmedChoices, hasSetupStatus, initialReview, setupTask,
  validationResult, type SetupTask,
} from './ui/setup-state.mts';
import { renderSetup } from './ui/setup-render.mts';

const VALIDATION_FAILURE = 'The setup check didn’t finish.';
const DRAFT_FAILURE = 'We couldn’t confirm whether your choice was saved.';
const SETUP_CHANGED = 'Your setup changed. Check your choices before you continue.';
const review = initialReview();
let failed = false;
let retired = false;
let workspaceRemoved = false;
let previewValueShown = false;
let setupFeedback = '';
let task: SetupTask | null = null;
const workspace = createSetupWorkspace({
  scoped: location.hash.startsWith('#journey='),
  send,
  changed() {
    desktopLaunch.observe(workspace.state.snapshot?.desktop_adopted === true);
    reconcile();
  },
});
const desktopLaunch = createDesktopLaunch({
  workspace: () => workspace.state.snapshot?.record ?? null,
  prepare: () => send({ type: WORKSPACE_MESSAGE_TYPE, action: 'prepare_launch' }),
  dispatch: url => window.location.assign(url),
  changed: render,
});
const client = createSurfaceClient(model => {
  if (model.status) failed = false;
  if (model.status && model.status.consent.mode !== 'revoked' && model.status.phase !== 'revoked') {
    review.revokedChoice = false;
  }
  reconcile();
}, () => { failed = true; render(); });

const page = createPageActions(client, render, {
  beforeAction: () => task?.task ?? null,
  async afterAction(previous, focused) {
    if (retired || !task) return true;
    const next = task.task;
    if (previous === next) {
      // The button has gone while our tab loads.
      if (focused?.classList.contains('reserved-empty')) element(task.heading).focus({ preventScroll: true });
      return true;
    }
    await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
    if (retired || next !== task?.task) return true;
    const active = document.activeElement;
    if (active !== focused && active !== document.body && active?.getClientRects().length) return true;
    document.querySelector('.onboarding-layout')?.scrollIntoView({ block: 'start', behavior: 'instant' });
    const heading = element(task.heading);
    if (heading.getClientRects().length) heading.focus({ preventScroll: true });
    return true;
  },
});

function workspaceReady() {
  const phase = workspace.state.phase;
  return !retired && (phase === 'ready' || phase === 'standalone');
}

function render() {
  if (retired) return;
  const model = client.model;
  const state = workspace.state;
  task = hasSetupStatus(model) && model.legal.configured && (state.phase !== 'reading' || state.snapshot !== null) && state.phase !== 'unavailable'
    ? setupTask(model, state, review) : null;
  renderSetup(model, state, task, review, desktopLaunch.state, failed, page);
  const issue = state.issue === 'save' ? DRAFT_FAILURE : state.issue === 'stale' ? SETUP_CHANGED
    : task?.validationFailed ? VALIDATION_FAILURE : '';
  const shown = element('feedback').textContent ?? '';
  if (issue && shown !== issue) page.feedback(issue, true);
  else if (!issue && setupFeedback && setupFeedback === shown) page.feedback('');
  setupFeedback = issue;
}

function reconcile() {
  if (retired) return;
  render();
  if (task?.previewValue && !previewValueShown) {
    previewValueShown = true;
    element('preview-metrics').dataset.arrive = 'true';
  } else if (!task?.previewValue) delete element('preview-metrics').dataset.arrive;
  if (task?.view === 'consent' && workspaceReady()) void validateReview();
}

async function validateReview(retry = false) {
  const flow = client.model.legal?.flow;
  if (!flow || !workspaceReady() || task?.view !== 'consent') return;
  const pending = beginValidation(review.validation, flow, retry);
  if (!pending) return;
  review.validation = pending;
  render();
  try {
    await send({ type: LEGAL_ACTIVATE_SOFTWARE_MESSAGE_TYPE, transactionId: pending.transactionId });
  } catch {
    // Check the recorded software status even if the command response was lost.
  }
  await client.sync();
  if (retired || review.validation !== pending) return;
  review.validation = validationResult(pending, client.model.legal?.flow);
  render();
}

async function recordAcknowledgment({ id, field }: typeof acknowledgments[number]) {
  const checkbox = input(id);
  const flow = client.model.legal?.flow;
  if (!workspaceReady() || !flow || task?.view !== 'consent') {
    checkbox.checked = Boolean(flow?.[field]);
    return;
  }
  if (!checkbox.checked || flow[field] || review.recording[field] === flow.transaction_id) return;
  const transactionId = flow.transaction_id;
  const type = field === 'terms_event_id' ? LEGAL_ACCEPT_TERMS_MESSAGE_TYPE : LEGAL_ACKNOWLEDGE_RISK_MESSAGE_TYPE;
  review.recording[field] = transactionId;
  page.feedback('');
  render();
  try {
    await send({ type, transactionId, occurredAt: new Date().toISOString() });
  } catch {
    // A confirmed record, including after a lost response, controls the checkbox.
  }
  await client.sync();
  if (retired || review.recording[field] !== transactionId) return;
  delete review.recording[field];
  const current = client.model.legal?.flow;
  if (current?.transaction_id === transactionId && !current[field]) {
    page.feedback(DRAFT_FAILURE, true);
  }
  reconcile();
}

type Navigation = 'preview' | 'full' | 'choose' | 'dismiss' | 'back' | 'decline';
let retryNavigation: Navigation | null = null;

async function navigate(action: Navigation, retry = false) {
  if (!workspaceReady()) return;
  const choice = action === 'preview' || action === 'full' ? { mode: action, stage: 'review' as const } : null;
  const dismissTask = action === 'decline' && Boolean(workspace.state.snapshot?.browser_task);
  const saved = retry ? await workspace.retry() : await workspace.save({ choice, requested: action === 'full' });
  retryNavigation = saved ? null : action;
  if (!saved || retired) return;
  review.dismissed = action === 'dismiss';
  if (action === 'choose' || choice) {
    const status = client.model.status;
    review.revokedChoice = status?.consent.mode === 'revoked' || status?.phase === 'revoked';
  }
  if (review.dismissed) review.revokedChoice = false;
  if (dismissTask) {
    await send({ type: WORKSPACE_MESSAGE_TYPE, action: 'dismiss_browser_task' });
    if (workspace.state.snapshot?.browser_task && workspace.state.phase !== 'reading') await workspace.load();
  }
  reconcile();
}

async function enableMode(mode: ActiveMode) {
  const { legal, status } = client.model;
  if (!workspaceReady() || !legal || !status || task?.view !== 'consent' || task.reviewMode !== mode
    || legal.flow.stage !== 'mode_selection' || !confirmedChoices(legal.flow)) return;
  const transactionId = legal.flow.transaction_id;
  const occurredAt = new Date().toISOString();
  const revision = workspace.revision;
  const current = workspace.state.snapshot;
  if (mode === 'full' && !current?.browser_task) return;
  const assertCurrent = () => {
    if (!workspaceReady() || revision !== workspace.revision || transactionId !== client.model.legal?.flow.transaction_id
      || status.consent.consent_epoch !== client.model.status?.consent.consent_epoch) throw new NoticeError(SETUP_CHANGED);
  };
  // The permission prompt must stay on the original user gesture.
  if (!hasModeAccess(status, mode)) await requestAnalyticsAccess(mode);
  assertCurrent();
  if (mode === 'full') {
    if (!current || !sameAdmission(current, await readSnapshot(send))) {
      throw new NoticeError('Open the browser setup step again to continue.');
    }
    assertCurrent();
  }
  try {
    await send({ type: LEGAL_CHOOSE_MODE_MESSAGE_TYPE, mode, transactionId, occurredAt,
      consentEpoch: status.consent.consent_epoch });
  } catch (error) {
    await client.sync();
    const model = client.model;
    const receipt = model.status?.consent.authorization_event_id;
    if (!receipt || receipt === status.consent.authorization_event_id || model.status?.consent.mode !== mode
      || model.legal?.flow.completed_event_id !== receipt || model.legal.requires_reauthorization !== false) throw error;
  }
  if (retired || revision !== workspace.revision) return;
  review.dismissed = false;
  retryNavigation = null;
  await workspace.save({ choice: null, ...(mode === 'preview' ? { requested: false } : {}) });
}

function controlCapture(action: 'pause' | 'resume') {
  if (!workspaceReady() || !canControlCapture(client.model)) return undefined;
  return transition(action, client.model);
}

async function runJourneyAction(action: string | undefined) {
  if (action === 'install_desktop') return downloadDesktop();
  if (!workspaceReady()) return;
  if (action === 'review_full') return navigate('full');
  if (action === 'choose_mode') return navigate('choose');
  if (action === 'pair' || action === 'cancel') {
    if (workspace.state.phase === 'standalone' && manualPairingAction(client.model) === action) client.post(action);
    return;
  }
  if (action === 'open_desktop') return desktopLaunch.launch();
  if (action === 'open_creator_account') return send({ type: OBSERVER_REOPEN_TYPE });
  if (action === 'restore_access') return restoreAccess(client.model);
  if (action === 'resume') return controlCapture('resume');
  return undefined;
}

async function downloadDesktop() {
  const url = secureExternalUrl(client.model.config.desktop_app_download_url);
  if (!url) throw new NoticeError('The desktop download is unavailable in this version.');
  await chrome.tabs.create({ url });
}

for (const ack of acknowledgments) {
  const checkbox = input(ack.id);
  checkbox.addEventListener('click', event => {
    if (!workspaceReady() || checkbox.getAttribute('aria-disabled') === 'true') event.preventDefault();
  });
  checkbox.addEventListener('change', () => { void recordAcknowledgment(ack); });
}
// A deleted setup must only be registered again by an explicit user action.
page.bind('runtime-retry', () => workspaceRemoved ? openSurface('setup') : workspace.load());
page.bind('retry-draft', () => retryNavigation ? navigate(retryNavigation, true) : workspace.retry());
page.bind('retry-validation', () => validateReview(true));
for (const mode of ['preview', 'full'] as const) {
  page.bind(`start-${mode}`, () => navigate(mode));
  page.bind(`enable-${mode}`, () => enableMode(mode));
}
element('review-details').addEventListener('click', () => {
  const details = dialog('mode-details');
  details.showModal();
  details.scrollTop = 0;
});

page.bind('review-full', () => navigate('full'));
page.bind('desktop-back', () => navigate('back'));
page.bind('not-now-preview', () => navigate('dismiss'));
page.bind('full-secondary', () => navigate('decline'));
for (const id of ['open-desktop', 'download-desktop', 'journey-primary', 'journey-secondary']) {
  page.bind(id, () => runJourneyAction(element(id).dataset.action));
}
page.bind('restore-access', () => restoreAccess(client.model));
page.bind('open-creator', () => openCreatorAccount());
page.bind('reopen-full-tab', () => send({ type: OBSERVER_REOPEN_TYPE }));
page.bind('pause', () => controlCapture('pause'));
page.bind('pause-full', () => controlCapture('pause'));
page.bind('resume-full', () => controlCapture('resume'));
page.bind('open-options', () => openSurface('options'));
page.bind('open-connection', () => openSurface('options', 'connection'));

element('preview-metrics').addEventListener('animationend', ({ animationName }) => {
  if (animationName === 'onboarding-arrive') delete element('preview-metrics').dataset.arrive;
});
for (const heading of document.querySelectorAll('h2')) heading.setAttribute('tabindex', '-1');
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === 'local' && changes[WORKSPACE_STATE_KEY]) {
    workspaceRemoved = changes[WORKSPACE_STATE_KEY].newValue === undefined;
  }
  if (area === 'session' && (changes[FULL_REVIEW_INTENT_KEY]?.newValue || changes[BROWSER_TASK_ENTRY_KEY])
    || area === 'local' && changes[BROWSER_TASK_ADOPTION_KEY]) { void workspace.load(); return; }
  if (area === 'local' && changes[WORKSPACE_STATE_KEY]) workspace.changedRecord(changes[WORKSPACE_STATE_KEY].newValue);
});
window.addEventListener('pagehide', () => {
  retired = true;
  workspace.stop();
  desktopLaunch.stop();
});
void workspace.load();
void client.start();
