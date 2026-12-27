import {
  UI_CLEAR_PREVIEW_MESSAGE_TYPE,
  UI_DELETE_LOCAL_DATA_MESSAGE_TYPE,
  DESKTOP_HANDOFF_WINDOW_KEY,
} from './contracts/browser.mts';
import { createSurfaceClient, openSurface, send, type SurfaceModel } from './ui/surface-client.mts';
import { manualPairingAction, phaseLabel } from './ui/presentation.mts';
import { element, main, dialog, show, text, renderLoading, renderReadiness, renderLegalLinks, createPageActions } from './ui/dom.mts';
import { transition, restoreAccess, allowHistory } from './ui/actions.mts';
import { createHandoffFinisher } from './ui/handoff.mts';

// Opened by the desktop app for the history permission: return once it is granted.
const finishHandoff = createHandoffFinisher();
function setPresentation() {
  const historyHandoff = location.hash === '#history';
  main().dataset.permissionHandoff = String(historyHandoff);
  const heading = document.querySelector('h1');
  if (!heading) throw new Error('Missing heading');
  heading.textContent = historyHandoff ? 'Allow message history' : 'Extension settings';
}
setPresentation();

let failed = false;
const client = createSurfaceClient((model) => { if (model.status) failed = false; render(model); }, () => { failed = true; render(client.model); });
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
  if (deadline && deadline > now && !desktopRuntimeReachable) {
    const until = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
    return deadline - now < 60_000
      ? 'Open the desktop app now to finish syncing.'
      : `Open the desktop app before ${until.format(deadline).replaceAll(' ', '\u00a0')} to finish syncing.`;
  }
  return (deadline && deadline <= now) || delivery.missing_message_count > 0
    ? 'Some messages may be missing from the desktop app.' : '';
}
function render(model: SurfaceModel) {
  const { status, legal } = model;
  renderLoading(status, failed, model.connectionRecovery);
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
  for (const id of ['capture', 'connection', 'data']) show(id, status !== null || id === 'connection' && historyHandoff && !failed);
  for (const id of mutations) page.lock(id, !status);
  show('open-code-comparison', canOpenCodeComparison(model));
  renderLegalLinks(legal);
  const historyChosen = status !== null && Boolean(status.history_choice_revision) && model.pairing.state === 'paired';
  const canAllowHistory = historyChosen && !status.history_permission;
  show('history', canAllowHistory);
  page.lock('history', !canAllowHistory);
  text('history-status', historyChosen
    ? status.history_permission ? 'Browser access allowed.'
      : 'You turned on message history in the desktop app. Allow the extension to read your older messages.'
    : status && historyHandoff ? 'Check your message history setting in the desktop app.' : '');
  if (historyHandoff && historyChosen && status.history_permission) void finishHandoff();
  if (!status) return;
  main().dataset.ready = 'true';
  text('mode-label', phaseLabel(status));
  text('site-access', status.onlyfans_permission ? 'Allowed for onlyfans.com' : 'Not allowed for onlyfans.com');
  show('revoke', status.onlyfans_permission || !['off', 'revoked'].includes(status.consent.mode));
  show('restore-access', status.phase === 'permission_required');
  text('brain-status', deliveryNotice(model) || (model.desktopRuntimeReachable ? 'Available on this computer.'
    : 'Open the desktop app to manage your analysis and stored messages.'));
  renderReadiness(model);
  // While the desktop app can control this browser, its Disconnect removes both sides.
  const forgettable = model.pairing.state === 'paired' && model.connectionRecovery === 'idle' && status.capture_control_owner === 'offline';
  show('forget-companion', forgettable);
  element('forget-companion').closest('.settings-row')?.classList.toggle('reserved-empty', !forgettable);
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
function destructive(id: string, title: string, body: string, label: string, operation: () => Promise<unknown>, success: string) {
  element(id).addEventListener('click', () => {
    if (page.busy) return;
    void confirmAction(title, body, label).then((confirmed) => { if (confirmed) void page.run(operation, success); });
  });
}
destructive('revoke', 'Revoke site access?',
  'Stops browser collection and removes site access. Saved extension data and desktop-stored messages remain.', 'Revoke access',
  () => transition('revoked', client.model), 'Site access revoked.');
destructive('forget-companion', 'Forget the desktop app?',
  'Ends this connection. Pair again to use Full analytics. Saved extension data and desktop-stored messages remain.', 'Forget',
  () => client.command('forget'), 'The desktop connection has been removed.');
destructive('delete-local-data', 'Delete extension data?',
  'Removes your extension data and saved setup choices, stops collection, revokes site access and disconnects the desktop app. Messages already stored by the desktop app are not deleted.',
  'Delete extension data', () => send({ type: UI_DELETE_LOCAL_DATA_MESSAGE_TYPE }), 'Extension data deleted.');
page.bind('clear-preview', () => send({ type: UI_CLEAR_PREVIEW_MESSAGE_TYPE }), 'Preview counts cleared.');
page.bind('restore-access', () => restoreAccess(client.model));
page.bind('history', () => allowHistory(client.model.status?.history_choice_revision));
page.bind('open-setup', () => openSurface('setup'));
page.bind('open-code-comparison', () => {
  if (canOpenCodeComparison(client.model)) return chrome.tabs.create({ url: chrome.runtime.getURL('setup.html') });
  return undefined;
});
page.bind('open-dashboard', () => chrome.tabs.create({ url: client.model.config.dashboard_url }));
page.bind('manage-desktop-data', () => chrome.tabs.create({ url: client.model.config.history_settings_url }));
element('open-connection-details').addEventListener('click', () => dialog('connection-details-dialog').showModal());
text('version-label', `Conversation Analytics · version ${chrome.runtime.getManifest().version}`);
for (const id of mutations) page.lock(id, true);
function focusSection() {
  setPresentation();
  const id = location.hash === '#data' ? 'data-title' : location.hash === '#connection' ? 'connection-title'
    : location.hash === '#history' ? 'history-title' : null;
  if (id) { element(id).scrollIntoView({ block: 'start' }); element(id).focus({ preventScroll: true }); }
}
window.addEventListener('hashchange', focusSection);
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === 'session' && changes[DESKTOP_HANDOFF_WINDOW_KEY]
    && location.hash === '#history' && client.model.pairing.state === 'paired'
    && client.model.status?.history_choice_revision && client.model.status.history_permission) void finishHandoff();
});
void client.start().then(focusSection);
