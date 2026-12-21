import { noticeText, secureExternalUrl, type SurfaceClient, type SurfaceModel } from './surface-client.mts';
import { statusPresentation, readinessLabels, type Journey } from './presentation.mts';
export function element(id: string) {
  const node = document.getElementById(id);
  if (!node) throw new Error(`Missing element ${id}`);
  return node;
}
function typedElement<T extends HTMLElement>(id: string, kind: { new(): T }) {
  const node = element(id);
  if (!(node instanceof kind)) throw new Error(`Invalid element ${id}`);
  return node;
}
export const input = (id: string) => typedElement(id, HTMLInputElement);
export const dialog = (id: string) => typedElement(id, HTMLDialogElement);
export const show = (id: string, visible: boolean) => element(id).classList.toggle('hidden', !visible);
export const text = (id: string, value: string) => { element(id).textContent = value; };
export function main() {
  const node = document.querySelector('main');
  if (!node) throw new Error('Missing main');
  return node;
}

// Reveal lower-page navigation after the first result, in its final position.
// The heading and loading notice stay visible, including during recovery.
export function renderLoading(status: SurfaceModel['status'], failed: boolean, connectionRecovery: SurfaceModel['connectionRecovery'] = 'idle', {
  unavailableMessage = "The app can't connect right now.",
} = {}) {
  main().dataset.initialized = String(Boolean(status) || failed);
  show('loading', !status && !failed);
  show('runtime-unavailable', !status && failed);
  const body = document.getElementById('runtime-body');
  if (body) {
    body.textContent = connectionRecovery === 'retrying'
      ? 'Connection interrupted. Reconnecting…'
      : unavailableMessage;
  }
  if (!status) main().removeAttribute('data-ready');
}

export function renderJourney(journey: Journey, model: SurfaceModel) {
  element('journey-card').dataset.tone = journey.tone;
  element('journey-card').dataset.journeyState = journey.id;
  text('journey-badge', statusPresentation(model).label);
  text('journey-title', journey.title); text('journey-body', journey.body);
}
export function renderReadiness(model: SurfaceModel) {
  const labels = readinessLabels(model);
  text('delivery-status', labels.connection); text('activation-status', labels.activation); text('analysis-status', labels.analysis);
}
export function renderLegalLinks(legal: SurfaceModel['legal']) {
  const bindings = legal?.configured ? legal.bindings : null;
  const instruments = bindings?.instruments;
  for (const [route, name] of [['/legal/extension-privacy', 'extension_privacy_notice'],
    ['/legal/creator-risk-disclosure', 'risk_disclosure']] as const) {
    for (const link of document.querySelectorAll<HTMLAnchorElement>(`a[href="${route}"]`)) link.dataset.legalInstrument = name;
  }
  for (const [selector, name] of [['#terms-link', 'terms_of_service'],
    ['#risk-link, [data-legal-instrument="risk_disclosure"]', 'risk_disclosure'],
    ['#privacy-link, .extension-privacy-link, [data-legal-instrument="extension_privacy_notice"]', 'extension_privacy_notice']] as const) {
    let url = null;
    try { if (bindings && instruments?.[name]) url = secureExternalUrl(new URL(instruments[name].public_url, bindings.public_origin).href); } catch {}
    for (const link of document.querySelectorAll<HTMLAnchorElement>(selector)) {
      link.setAttribute('aria-disabled', String(url === null));
      if (link.id === 'privacy-link') link.textContent = url ? 'Extension Privacy Notice' : 'Privacy information unavailable';
      if (url) { link.href = url; link.target = '_blank'; link.rel = 'noopener noreferrer'; }
      else link.removeAttribute('href');
    }
  }
}

export type PageActions = ReturnType<typeof createPageActions>;
type Operation = () => unknown;
interface ActionHooks<T> {
  beforeAction: () => T;
  afterAction: (previous: T, focused: Element | null) => boolean | void | Promise<boolean | void>;
}

export function createPageActions<T>(client: SurfaceClient, render: (model: SurfaceModel) => void, hooks?: ActionHooks<T>) {
  let busy = false;
  function lock(id: string, locked: boolean) {
    const control = element(id);
    if (!(control instanceof HTMLButtonElement || control instanceof HTMLInputElement)) throw new Error(`Invalid control ${id}`);
    control.dataset.locked = String(locked);
    control.disabled = busy || locked;
  }
  function setBusy(value: boolean) {
    busy = value;
    for (const control of document.querySelectorAll<HTMLButtonElement | HTMLInputElement>('button, input')) control.disabled = busy || control.dataset.locked === 'true';
    main().setAttribute('aria-busy', String(busy));
  }
  function feedback(value: string, error = false) {
    text('feedback', value); element('feedback').dataset.error = String(error);
  }
  async function run(operation: Operation, success = '') {
    if (busy) return;
    const focused = document.activeElement;
    const previous = hooks?.beforeAction();
    const afterAction = hooks && previous !== undefined ? () => hooks.afterAction(previous, focused) : null;
    setBusy(true); feedback('');
    try {
      // Call before the first await: browser permission prompts need this click.
      await operation();
      await client.sync();
      if (success) feedback(success);
    } catch (error) {
      await client.sync();
      feedback(noticeText(error, 'That did not complete.'), true);
    } finally {
      setBusy(false); render(client.model);
      const handled = await afterAction?.();
      if (!handled && focused instanceof HTMLElement && (focused.getClientRects().length === 0 || focused.hasAttribute('disabled'))) {
        const target = [...document.querySelectorAll<HTMLElement>('h2, #journey-primary')].find((node) => node.getClientRects().length > 0);
        if (target) { target.setAttribute('tabindex', '-1'); target.focus(); }
      }
    }
  }
  function bind(id: string, operation: Operation, success = '') {
    element(id).addEventListener('click', () => { void run(operation, success); });
  }
  return { lock, run, bind, feedback, get busy() { return busy; } };
}
