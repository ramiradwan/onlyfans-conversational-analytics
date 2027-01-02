import {
  dialog, element, input, show, text, renderLoading, renderLegalLinks, type PageActions,
} from './dom.mts';
import { secureExternalUrl, type SurfaceModel } from './surface-client.mts';
import {
  hasModeAccess, manualPairingAction, canControlCapture, desktopOwnsCapture, connectionLabel, tabClosed,
  isPreview, type Journey,
} from './presentation.mts';
import { accountSetup, asksForAccount, desktopSetup } from '../runtime/customer-journey.mts';
import { hasPreviewActivity } from './setup-requirement.mts';
import { previewDays } from './preview-counts.mts';
import type { LaunchState } from './desktop-launch.mts';
import type { SetupWorkspace } from './setup-choice.mts';
import {
  acknowledgments, confirmedChoices, hasSetupStatus,
  type ReadyModel, type ReviewState, type SetupTask,
} from './setup-state.mts';

type Controls = Pick<PageActions, 'lock'>;

function renderModeReview(model: ReadyModel, task: SetupTask, review: ReviewState, page: Controls, pending: boolean) {
  const { legal: { flow }, status } = model;
  const mode = task.reviewMode;
  const ready = confirmedChoices(flow) && flow.stage === 'mode_selection';
  const full = mode === 'full';
  text('activation-title', full ? 'Before you enable Full analytics' : 'Before you enable Preview');
  show('preview-disclosure', !full);
  show('full-disclosure', full);
  show('preview-details', !full);
  show('full-details', full);
  show('enable-preview', !full);
  show('enable-full', full);
  show('full-tab-notice', full);
  show('not-now-preview', !full);
  show('full-secondary', full);
  show('review-full', !full);
  text('full-secondary', status.consent.mode === 'preview' ? 'Keep Preview' : 'Not now');
  show('mode-permission-note', !hasModeAccess(status, mode));
  show('retry-validation', task.validationFailed);
  page.lock('enable-preview', !ready || pending);
  page.lock('enable-full', !ready || pending);
  for (const { id, field, status: statusId } of acknowledgments) {
    const recorded = Boolean(flow[field]);
    const saving = review.recording[field] === flow.transaction_id;
    const checkbox = input(id);
    checkbox.checked = recorded || saving;
    checkbox.setAttribute('aria-disabled', String(recorded || saving || pending));
    text(statusId, recorded ? 'Recorded' : saving ? 'Saving…' : '');
  }
}

function toneIcon(tone: string, fallback: string) {
  if (tone === 'progress') return 'pending';
  if (tone === 'success') return 'done';
  if (tone === 'error') return 'error';
  if (tone === 'warning') return 'attention';
  return fallback;
}

// Measure the other state in each passive transition so the controls stay under the pointer.
function alternateDesktopMessage(journey: Journey | null) {
  if (journey?.id === 'pairing_in_progress') return { ...desktopSetup.failed, connection: desktopSetup.unconfirmed.title };
  if (journey?.id === 'pairing_failed') return { ...desktopSetup.waiting, connection: 'Connecting…' };
  if (journey?.id === 'desktop_update_needed') {
    return { title: desktopSetup.waiting.title, body: desktopSetup.failed.body, connection: desktopSetup.unconfirmed.title };
  }
  if (journey?.id === 'desktop_app_needed') return { title: accountSetup.unread.title, body: desktopSetup.unconfirmed.body, connection: '' };
  if ((journey?.id === 'desktop_app_unavailable' || journey?.id === 'full_unavailable')
    && journey.body && journey.primaryAction !== 'open_creator_account') {
    return { title: accountSetup.unread.title, body: desktopSetup.needed.body, connection: 'Not connected' };
  }
  if (asksForAccount(journey) || journey?.title === desktopSetup.waiting.title) {
    return { title: accountSetup.unread.title, body: desktopSetup.needed.body, connection: '' };
  }
  return null;
}

function renderDesktop(model: ReadyModel, journey: Journey | null, launch: LaunchState,
  workspace: SetupWorkspace, page: Controls) {
  const opening = launch === 'opening';
  const manualAction = workspace.phase === 'standalone' ? manualPairingAction(model) : null;
  const comparison = model.pairing?.state === 'compare' && model.pairing.owns_attempt && model.pairing.comparison_code;
  const compare = journey?.id === 'pairing_in_progress' && typeof comparison === 'string';
  const passiveConnection = journey?.id === 'setup_incomplete' && model.pairing?.state === 'unavailable';
  const launchUnconfirmed = launch === 'unconfirmed' && (!journey || journey.id === 'desktop_app_needed');
  const fullReady = journey?.id === 'full_ready';
  const openOnlyFans = journey?.primaryAction === 'open_creator_account';
  const openingTab = journey?.title === accountSetup.waiting.title;
  const status = passiveConnection ? '' : opening ? 'Waiting for the desktop app…'
    : launch === 'adopted' && !journey ? 'The desktop app has this browser’s setup request. Continue there.'
      : launchUnconfirmed ? 'Connection not confirmed' : '';
  const tone = journey?.tone ?? 'info';
  const icon = compare ? 'link' : fullReady || journey?.id === 'activation_required' ? 'insights'
    : openOnlyFans ? journey.id === 'full_unavailable' ? 'pause' : 'browser'
      : journey?.id === 'activation_unavailable' || passiveConnection && tone === 'warning' ? 'offline'
        : opening && status && tone === 'progress' ? 'app' : toneIcon(tone, 'app');
  element('desktop-entry').dataset.tone = tone;
  element('desktop-entry').dataset.journeyState = journey?.id ?? 'extension.full_handoff';
  element('desktop-entry').dataset.launchState = launch;
  element('desktop-entry').dataset.composition = compare ? 'decision' : 'guided';
  element('desktop-icon-mark').dataset.icon = icon;
  const alternate = compare || manualAction ? null : alternateDesktopMessage(journey);
  element('desktop-heading').dataset.alternate = alternate?.title ?? '';
  element('desktop-instruction').dataset.alternate = alternate?.body ?? '';
  element('desktop-connection').dataset.alternate = alternate?.connection ?? '';
  text('desktop-entry-title', journey?.title ?? desktopSetup.needed.title);
  text('desktop-entry-body', manualAction === 'pair' && model.pairing.state !== 'desktop_update_needed'
    ? 'In the desktop app, choose “Compare connection codes” first.'
    : journey?.body ?? desktopSetup.needed.body);
  text('desktop-launch-message', status);
  element('desktop-launch-mark').dataset.icon = opening ? 'pending' : launchUnconfirmed ? 'attention' : 'done';
  show('desktop-launch-status', Boolean(status));
  const desktopResources = !passiveConnection && !fullReady && !compare && !model.desktopRuntimeReachable;
  show('desktop-setup-code', desktopResources && !manualAction && !model.pairing?.desktop_control);
  text('desktop-comparison-code', compare ? `${comparison.slice(0, 3)} ${comparison.slice(3)}` : '');
  show('desktop-comparison-code', Boolean(compare));
  const desktopLabel = (fullReady || openOnlyFans) && journey.primaryLabel ? journey.primaryLabel : 'Open desktop app';
  const manualLabels = { pair: 'Compare connection codes', cancel: 'Cancel comparison' };
  const updateFirst = journey?.primaryAction === 'install_desktop';
  const connect = {
    action: manualAction ?? (openOnlyFans ? 'open_creator_account' : 'open_desktop'),
    label: manualAction ? manualLabels[manualAction] : desktopLabel,
    visible: !passiveConnection,
    locked: opening || openingTab || (!manualAction && !openOnlyFans && !workspace.snapshot),
  };
  const download = {
    action: 'install_desktop',
    label: updateFirst ? journey.primaryLabel : 'Download for Windows',
    visible: updateFirst || desktopResources && secureExternalUrl(model.config.desktop_app_download_url) !== null,
    locked: false,
  };
  // Measure the labels these buttons have in the neighbouring states, like the texts above.
  const usual = updateFirst && alternate ? [connect.label, 'Download for Windows'] : ['', ''];
  for (const [id, button, other] of [['open-desktop', updateFirst ? download : connect, usual[0]],
    ['download-desktop', updateFirst ? connect : download, usual[1]]] as const) {
    element(id).dataset.action = button.action;
    element(id).dataset.alternate = other;
    text(id, button.label);
    show(id, button.visible);
    page.lock(id, button.locked);
  }
  // Without an account the app is not the next step, and while our tab loads there is nothing to
  // press. These rows keep their place, because the next state can need them.
  for (const id of ['desktop-setup-code', 'download-desktop']) element(id).classList.toggle('reserved-empty', openOnlyFans || openingTab);
  element('open-desktop').classList.toggle('reserved-empty', openingTab);
}

function renderFullStatus(model: ReadyModel, task: SetupTask) {
  const { status, legal } = model;
  const full = status.consent.mode === 'full';
  const controlled = desktopOwnsCapture(model);
  const local = canControlCapture(model);
  const visible = task.fullWorkspace && task.view === 'desktop';
  show('full-status', visible);
  if (!visible) return;
  const connection = connectionLabel(model);
  text('desktop-status', connection === task.journey.title ? '' : connection);
  const closed = full && tabClosed(status);
  show('full-tab', closed);
  // The main button already opens OnlyFans while the account is missing.
  show('reopen-full-tab', closed && task.journey.primaryAction !== 'open_creator_account');
  show('desktop-control-note', controlled);
  text('desktop-control-note', full ? 'Pause in the desktop app.' : 'Resume in the desktop app.');
  show('pause-full', full && local);
  show('resume-full', !full && local && !legal.requires_reauthorization);
}

const countFormat = new Intl.NumberFormat();
const compactCount = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 0 });

function renderCount(field: HTMLElement, value: number) {
  const exact = Number.isSafeInteger(value) ? countFormat.format(value) : '—';
  // Keep the entire supported Preview range exact. A larger legacy total can
  // use the shorter display without losing the accessible value.
  const display = value > 9_999_999 ? '10M+' : value > 99_999 ? compactCount.format(value) : exact;
  field.textContent = display;
  field.dataset.wide = String(display.length > 3);
  if (display !== exact) {
    field.title = exact;
    field.setAttribute('aria-label', exact);
  } else {
    field.removeAttribute('title');
    field.removeAttribute('aria-label');
  }
}

function renderDays(summary: ReadyModel['status']['preview']) {
  const days = previewDays(summary);
  show('preview-chart', days.length > 0);
  if (!days.length) return;
  element('preview-days').replaceChildren(...days.map(({ day, label, count, share, highest }) => {
    const item = document.createElement('li');
    const date = document.createElement('time');
    date.dateTime = day;
    date.textContent = label;
    const value = document.createElement('b');
    renderCount(value, count);
    const bar = document.createElement('span');
    bar.setAttribute('aria-hidden', 'true');
    bar.style.setProperty('--share', String(share));
    item.dataset.highest = String(highest);
    item.append(date, value, bar);
    return item;
  }));
}

function renderPreview(model: ReadyModel, task: SetupTask) {
  const { status } = model;
  const summary = status.preview;
  const paused = status.consent.mode === 'paused';
  const activity = paused ? hasPreviewActivity(status) : task.previewValue;
  const inactive = status.observer?.attachment !== 'ready' || status.reload_required || status.phase !== 'preview';
  const badge = paused ? 'Paused' : inactive ? 'Not counting' : activity ? 'Preview' : '';
  text('journey-title', activity ? 'Last 7 days' : 'Preview');
  text('journey-badge', badge);
  element('journey-icon-mark').dataset.icon = paused ? 'pause' : 'browser';
  text('journey-body', activity
    ? 'Counts include only messages that loaded in this browser for the most recent creator account. Each day starts at midnight UTC.'
    : paused ? task.journey.body : summary?.limited ? '' : task.journey.body);
  show('preview-summary', activity);
  show('preview-limit', summary?.limited === true);
  show('open-creator', !paused && !activity && !summary?.limited);
  show('pause', !paused && canControlCapture(model));
  if (!activity) { show('preview-chart', false); return; }
  renderCount(element('messages-count'), summary.message_observations);
  renderCount(element('chats-count'), summary.chat_observations);
  renderCount(element('inbound-count'), summary.inbound_observations);
  renderCount(element('outbound-count'), summary.outbound_observations);
  const unknown = summary.unknown_direction_observations;
  text('unknown-direction', unknown > 0 ? `Unknown sender for ${countFormat.format(unknown)} ${unknown === 1 ? 'message' : 'messages'}.` : '');
  renderDays(summary);
}

function renderJourneyActions(model: ReadyModel, task: SetupTask) {
  const { status, legal } = model;
  const { journey: currentJourney, browserAccessReady } = task;
  const preview = isPreview(status) && task.view === 'journey' && !browserAccessReady;
  const openingTab = currentJourney.title === accountSetup.waiting.title;
  const icon = ['paused', 'analytics_off'].includes(currentJourney.id) ? 'pause'
    : currentJourney.primaryAction === 'open_creator_account' ? 'browser' : toneIcon(currentJourney.tone, 'info');
  element('journey-icon-mark').dataset.icon = icon;
  const card = element('journey-card');
  card.dataset.tone = currentJourney.tone;
  card.dataset.journeyState = currentJourney.id;
  card.dataset.composition = preview ? 'value' : 'guided';
  show('preview-metrics', preview);
  if (preview) renderPreview(model, task);
  else {
    text('journey-title', currentJourney.title);
    text('journey-body', currentJourney.body);
    text('journey-badge', '');
    show('pause', false);
  }
  for (const [id, action, label] of [['journey-primary', currentJourney.primaryAction, currentJourney.primaryLabel],
    ['journey-secondary', currentJourney.secondaryAction, currentJourney.secondaryLabel]] as const) {
    element(id).dataset.action = action ?? ''; text(id, label ?? '');
    show(id, Boolean(action) && action !== 'pair' && action !== 'cancel_pairing'
      && (action !== 'resume' || canControlCapture(model)));
  }
  // The account can become known, or be missed, while the page is open. Every state has the same height.
  const account = asksForAccount(currentJourney);
  element('journey-title').dataset.alternate = account || browserAccessReady ? accountSetup.unread.title : '';
  element('journey-body').dataset.alternate = account || browserAccessReady ? accountSetup.missing.body : '';
  if (openingTab) show('journey-primary', true);
  element('journey-primary').classList.toggle('reserved-empty', openingTab);
  if (browserAccessReady) {
    text('journey-title', 'Browser access is ready'); text('journey-badge', '');
    text('journey-body', 'Continue in the desktop app.'); element('journey-icon-mark').dataset.icon = 'done';
    text('journey-primary', 'Open desktop app'); show('journey-primary', true);
    element('journey-primary').dataset.action = 'open_desktop'; show('journey-secondary', false);
  }
  show('review-notice', legal.requires_reauthorization === true);
}

export function renderSetup(model: SurfaceModel, workspace: SetupWorkspace, task: SetupTask | null,
  review: ReviewState, launch: LaunchState, failed: boolean, page: Controls) {
  const main = document.querySelector('main');
  if (!main) throw new Error('Missing setup page');
  const pending = workspace.phase === 'reading' || workspace.phase === 'saving';
  const unavailable = workspace.phase === 'unavailable' && hasSetupStatus(model);
  const loaded = hasSetupStatus(model) && (workspace.phase !== 'reading' || workspace.snapshot !== null) && !unavailable;
  if (loaded || failed || unavailable) main.dataset.presentationReady = 'true';
  for (const id of ['start-choice', 'desktop-entry', 'mode-choice', 'access-card', 'journey-card',
    'legal-unavailable', 'full-status', 'review-notice', 'retry-draft', 'windows-requirement']) show(id, false);
  renderLoading(loaded ? model.status : null, failed || unavailable, model.connectionRecovery, {
    unavailableMessage: unavailable ? 'Your setup couldn’t be loaded.' : 'Open this page again from the browser toolbar.',
  });
  text('runtime-title', model.deletionIncomplete ? 'Some extension data may remain' : 'The extension isn’t responding');
  if (model.deletionIncomplete) text('runtime-body', 'Open Settings to retry deletion.');
  show('runtime-retry', unavailable && !model.deletionIncomplete);
  renderLegalLinks(model.legal);
  if (task?.view !== 'consent') dialog('mode-details').close();
  if (!loaded || !hasSetupStatus(model)) {
    if (failed || unavailable) {
      main.dataset.task = 'unavailable';
      main.dataset.requirement = 'runtime-status';
    } else {
      delete main.dataset.task;
      delete main.dataset.requirement;
    }
    delete main.dataset.ready;
    return;
  }
  main.dataset.ready = 'true';
  if (!task) {
    main.dataset.task = 'legal-unavailable';
    main.dataset.requirement = 'legal-information';
    show('legal-unavailable', true);
    text('step-summary', 'Setup unavailable');
    return;
  }
  const { view, fullWorkspace, journey } = task;
  const { status, legal } = model;
  const mode = status.consent.mode;
  main.dataset.task = task.task;
  main.dataset.requirement = task.requirement;
  main.dataset.step = view;
  show('retry-draft', workspace.issue === 'save');
  show('desktop-entry', view === 'desktop');
  renderDesktop(model, fullWorkspace && !legal.requires_reauthorization ? journey : null, launch, workspace, page);
  show('desktop-back', mode !== 'full' && status.consent.resume_mode !== 'full');
  text('desktop-back', mode === 'preview' ? 'Keep Preview' : 'Back');
  show('mode-choice', view === 'consent');
  show('windows-requirement', view === 'consent');
  if (view === 'consent') renderModeReview(model, task, review, page, pending);
  show('start-choice', view === 'start');
  show('access-card', view === 'access');
  show('journey-card', view === 'journey');
  text('access-title', journey.title);
  text('access-body', journey.body);
  element('access-icon-mark').dataset.icon = 'attention';
  show('restore-access', status.phase === 'permission_required');
  renderJourneyActions(model, task);
  renderFullStatus(model, task);
  const announcement = [element(task.heading).textContent, view === 'journey' && element('journey-badge').textContent]
    .filter(Boolean).join('. ');
  if (element('step-summary').textContent !== announcement) text('step-summary', announcement);
}
