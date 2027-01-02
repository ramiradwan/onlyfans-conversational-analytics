import {
  UI_CLEAR_PREVIEW_MESSAGE_TYPE,
  DESKTOP_HANDOFF_WINDOW_KEY,
  OBSERVER_REOPEN_TYPE,
} from './contracts/browser.mts';
import { createSurfaceClient, isFullFamilyStatus, NoticeError, openSurface, send, type SurfaceModel } from './ui/surface-client.mts';
import { missingAccount } from './runtime/customer-journey.mts';
import { desktopOwnsCapture, manualPairingAction, phaseLabel } from './ui/presentation.mts';
import { element, main, dialog, show, text, renderLoading, renderReadiness, renderLegalLinks, createPageActions } from './ui/dom.mts';
import { transition, restoreAccess, allowHistory } from './ui/actions.mts';
import { supportChannelLabels } from './ui/support-channels.mts';
import { createHandoffFinisher, hasHistoryAccess, historyHandoffReady } from './ui/handoff.mts';

// Opened by the desktop app for the history permission: return once it is granted.
const finishHandoff = createHandoffFinisher(() => historyHandoffReady(client.model));
function setPresentation() {
  const historyHandoff = location.hash === '#history';
  main().dataset.permissionHandoff = String(historyHandoff);
  const heading = document.querySelector('h1');
  if (!heading) throw new Error('Missing heading');
  heading.textContent = historyHandoff ? 'Allow browser access for message history' : 'Settings';
}
setPresentation();

let failed = false;
const client = createSurfaceClient((model) => {
  if (model.status) failed = false;
  render(model);
  void finishHandoff();
}, () => { failed = true; render(client.model); });

function renderSupport() {
  const links = element('support-links');
  for (const [channel, href] of Object.entries(client.model.config.support_channels)) {
    const link = document.createElement('a');
    link.textContent = supportChannelLabels[channel as keyof typeof supportChannelLabels];
    link.href = href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    links.append(link);
  }
  show('support', links.childElementCount > 0);
}

const page = createPageActions(client, render);
// Pause lives in the setup page, or in the desktop app while it can control this browser.
const mutations = ['revoke', 'forget-companion', 'history', 'clear-preview', 'delete-local-data', 'restore-access'];
function canOpenCodeComparison(model: SurfaceModel) {
  return location.hash !== '#history' && manualPairingAction(model) === 'pair';
}
function deliveryNotice(model: SurfaceModel) {
  const { status, desktopRuntimeReachable } = model;
  const delivery = status?.delivery;
  if (!delivery || status.consent.mode !== 'full') return '';
  const deadline = delivery.pending_expires_at;
  const now = Date.now();
  const gap = (deadline && deadline <= now) || delivery.missing_message_count > 0
    ? 'Some messages may be missing from the desktop app.' : '';
  if (deadline && deadline > now && !desktopRuntimeReachable) {
    const until = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
    const action = deadline - now < 60_000
      ? 'Open the desktop app now to finish syncing.'
      : `Open the desktop app before ${until.format(deadline).replaceAll(' ', '\u00a0')} to finish syncing.`;
    return gap ? `${action} ${gap}` : action;
  }
  return gap;
}
function render(model: SurfaceModel) {
  const { status, legal } = model;
  renderLoading(status, failed, model.connectionRecovery);
  main().dataset.deletionIncomplete = String(model.deletionIncomplete);
  show('delete-recovery', model.deletionIncomplete);
  page.lock('retry-deletion', !model.deletionIncomplete);
  if (model.deletionIncomplete) {
    show('runtime-unavailable', false);
    show('loading', false);
  }
  text('runtime-title', model.connectionRecovery === 'retrying'
    ? 'The extension is reconnecting' : 'Extension status is unavailable');
  const historyHandoff = main().dataset.permissionHandoff === 'true';
  const historyStatus = element('history-status');
  const historyStatusRegion = historyStatus.closest('.options-state');
  if (!historyStatusRegion) throw new Error('Missing history status region');
  const historyChecking = historyHandoff && !status && !failed;
  if (historyChecking) {
    show('loading', false);
    historyStatusRegion.setAttribute('aria-busy', 'true');
  } else historyStatusRegion.removeAttribute('aria-busy');
  show('capture', status !== null);
  show('connection', status !== null || historyHandoff && !failed);
  // Clearing doesn't need readable counts. Keep it available after a failed load.
  const canClear = status !== null || (failed && !historyHandoff && !model.deletionIncomplete && model.connectionRecovery !== 'retrying');
  show('data', canClear);
  for (const id of mutations) page.lock(id, id === 'clear-preview' || id === 'delete-local-data' ? !canClear : !status);
  show('open-code-comparison', canOpenCodeComparison(model));
  renderLegalLinks(legal);
  const historyChosen = status !== null && Boolean(status.history_choice_revision) && model.pairing.state === 'paired';
  const historyOnly = status?.history_permission && !status.onlyfans_permission;
  const canAllowHistory = historyChosen && !hasHistoryAccess(status);
  show('history', canAllowHistory);
  page.lock('history', !canAllowHistory);
  const access = historyOnly ? 'Site access is required.'
    : hasHistoryAccess(status) ? 'Browser access allowed.' : 'Browser access not allowed.';
  const historyNote = historyHandoff && !historyChosen ? 'Check your message history setting in the desktop app.'
    : historyHandoff && canAllowHistory
    ? 'You turned on message history in the desktop app. The extension needs permission to request older chats and messages from OnlyFans.'
    : status?.history_disabled && model.pairing.state === 'paired' ? 'Off in the desktop app. ' + access : access;
  text('history-status', status ? historyNote : '');
  if (!status) return;
  main().dataset.ready = 'true';
  const account = missingAccount(status);
  text('mode-label', status.phase === 'identity' && model.pairing.state === 'paired' ? 'Not connected' : phaseLabel(status));
  text('site-access', historyOnly ? 'Site access is off. Message history permission is still granted.'
    : status.onlyfans_permission ? 'Allowed' : 'Not allowed');
  const hasAccess = status.onlyfans_permission || status.history_permission;
  show('revoke', hasAccess || status.revocation_incomplete || !['off', 'revoked'].includes(status.consent.mode));
  text('revoke-label', hasAccess ? 'Remove' : 'Turn off analytics');
  element('revoke').setAttribute('aria-label', hasAccess ? 'Remove browser access' : 'Turn off analytics');
  show('restore-access', status.phase === 'permission_required');
  const desktopAvailable = model.desktopRuntimeReachable
    || (status.consent.mode === 'paused' && model.pairing.state === 'paired' && desktopOwnsCapture(model));
  // While our tab loads there is nothing to press.
  page.lock('open-dashboard', account ? !account.label : !desktopAvailable);
  text('open-dashboard', account?.label ?? 'Open desktop app');
  page.lock('manage-desktop-data', !desktopAvailable);
  const guidance = desktopAvailable || !isFullFamilyStatus(status) ? ''
    : model.pairing.state === 'desktop_update_needed' ? 'Update the desktop app on this computer.' : 'Open the desktop app on this computer.';
  text('brain-status', account ? account.title + (account.label ? '.' : '') : deliveryNotice(model) || guidance);
  renderReadiness(model);
  // While the desktop app can control this browser, its Disconnect removes both sides.
  const forgettable = model.pairing.state === 'paired' && model.connectionRecovery === 'idle' && status.capture_control_owner === 'offline';
  show('forget-companion', forgettable);
  const incompatible = status.delivery?.startup_error_code === 'incompatible_ingestion_storage';
  const pending = status.delivery?.pending_entries;
  text('pending-count', incompatible || pending == null ? 'Unknown' : new Intl.NumberFormat().format(pending));
  const drops = Object.values(status.delivery?.capture_drop_counts ?? {}).reduce((sum, count) => sum + (Number.isSafeInteger(count) ? count : 0), 0);
  element('capture-health').classList.toggle('storage-warning', incompatible);
  text('capture-health', incompatible ? 'Your data is still saved here, but this version can’t read it. Use a new browser profile to continue.'
    : status.delivery?.startup_error_code ? 'Full analytics could not start. Open the desktop app.'
    : drops ? `${new Intl.NumberFormat().format(drops)} updates could not be recorded.` : 'No capture issues reported.');
  text('history-health', status.delivery?.history_error_code === 'operator_paused' ? 'Message history is paused.'
    : status.delivery?.browser_tab_sleeping
    ? 'Your browser paused the creator site. Open the tab to continue.'
    : status.delivery?.history_error_code ? 'Message history needs attention in the desktop app.' : '');
}
function confirmAction(title: string, body: string, label: string) {
  const confirmation = dialog('confirm-dialog');
  if (confirmation.open) return Promise.resolve(false);
  text('confirm-title', title); text('confirm-body', body); text('confirm-action', label);
  confirmation.returnValue = '';
  return new Promise<boolean>((resolve) => {
    confirmation.addEventListener('close', () => resolve(confirmation.returnValue === 'confirm'), { once: true });
    confirmation.showModal();
  });
}
async function confirmChange(operation: () => Promise<unknown>) {
  try {
    await operation();
  } catch (error) {
    throw new NoticeError(error instanceof Error && error.message === 'delete_not_saved'
      ? 'We couldn’t save your deletion request. Try again.'
      : 'We couldn’t confirm the change. Check Settings before trying again.');
  }
}
async function confirmAndRun(title: string, body: string, label: string, operation: () => Promise<unknown>, success: string) {
  if (page.busy || !await confirmAction(title, body, label)) return;
  await page.run(() => confirmChange(operation), success);
}
element('revoke').addEventListener('click', () => {
  const { status } = client.model;
  if (!status) return;
  const remove = status.onlyfans_permission || status.history_permission;
  const effect = 'The extension stops saving and sending new activity. Saved data stays in the browser and the desktop app.';
  void confirmAndRun(remove ? 'Remove browser access to OnlyFans?' : 'Turn off analytics?',
    remove ? 'This removes any remaining site and message history permissions. ' + effect : effect,
    remove ? 'Remove access' : 'Turn off analytics', () => transition('revoked', client.model),
    remove ? 'Browser access removed.' : 'Analytics turned off.');
});
element('forget-companion').addEventListener('click', () => void confirmAndRun('Forget the desktop app?',
  'This disconnects the app. Saved data stays in the browser and the app.', 'Forget',
  () => client.command('forget'), 'This browser is disconnected from the desktop app.'));
element('delete-local-data').addEventListener('click', () => void confirmAndRun('Delete extension data?',
  'This deletes your saved choices, Preview counts and other extension data in this browser profile. Messages the desktop app hasn’t saved may be lost. The extension stops saving and sending new activity, removes site access and disconnects the app. Messages already saved in the app stay there.',
  'Delete extension data', () => client.deleteLocalData(), 'Extension data deleted.'));
page.bind('retry-deletion', () => confirmChange(() => client.deleteLocalData(true)), 'Extension data deleted.');
page.bind('clear-preview', () => confirmChange(() => send({ type: UI_CLEAR_PREVIEW_MESSAGE_TYPE })), 'Preview counts cleared.');
page.bind('restore-access', () => restoreAccess(client.model));
page.bind('history', () => allowHistory(client.model.status?.history_choice_revision));
page.bind('open-setup', () => openSurface('setup'));
page.bind('open-code-comparison', () => {
  if (canOpenCodeComparison(client.model)) return chrome.tabs.create({ url: chrome.runtime.getURL('setup.html') });
  return undefined;
});
page.bind('open-dashboard', () => missingAccount(client.model.status)
  ? send({ type: OBSERVER_REOPEN_TYPE }) : chrome.tabs.create({ url: client.model.config.dashboard_url }));
page.bind('manage-desktop-data', () => chrome.tabs.create({ url: client.model.config.history_settings_url }));
element('open-connection-details').addEventListener('click', () => dialog('connection-details-dialog').showModal());
text('version-label', `Conversation Analytics · version ${chrome.runtime.getManifest().version}`);
for (const id of mutations) page.lock(id, true);
function focusSection() {
  setPresentation();
  render(client.model);
  void finishHandoff();
  if (client.model.deletionIncomplete) { element('delete-warning').focus(); return; }
  const id = location.hash === '#data' ? 'data-title' : location.hash === '#connection' ? 'connection-title'
    : location.hash === '#history' ? 'history-title' : null;
  if (id) { element(id).scrollIntoView({ block: 'start' }); element(id).focus({ preventScroll: true }); }
}
window.addEventListener('hashchange', focusSection);
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === 'session' && changes[DESKTOP_HANDOFF_WINDOW_KEY]) void finishHandoff();
});
void client.start().then(() => { renderSupport(); focusSection(); });
