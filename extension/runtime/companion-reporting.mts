import type { CompanionChannel } from '../transport/companion-channel.mts';
import type { ControlIdentity } from '../contracts/capture-control.mts';
import type { CaptureControlStatus } from './capture-control.mts';
import type { BrowserSurface } from './browser-surface.mts';

export interface ReportSources {
  readFullPresentationIntent?: (account: string) => Promise<unknown>;
  readCaptureControlStatus?: (identity: ControlIdentity) => Promise<CaptureControlStatus | null>;
}

interface ReportOptions extends ReportSources {
  controlChannel: () => CompanionChannel | null;
  notifySurfaces: () => void;
  advertise: (channel: CompanionChannel) => void;
}

function unsupported(error: unknown) {
  return typeof error === 'object' && error !== null && 'code' in error && error.code === 'unknown_method';
}

// Each acknowledgment belongs to one channel and one surface revision.
// Receiving the same value again after a change still requires a fresh acknowledgment.
export function createCompanionReports({
  readFullPresentationIntent, readCaptureControlStatus, controlChannel, notifySurfaces, advertise,
}: ReportOptions) {
  let lastSurface: BrowserSurface | null = null;
  let lastSurfaceEncoded: string | null = null;
  let reportedSurfaceChannel: CompanionChannel | null = null;
  let surfaceRevision = 0;
  function current(channel: CompanionChannel, revision: number) {
    return channel === controlChannel() && revision === surfaceRevision;
  }

  function controlReady() {
    const channel = controlChannel();
    return channel !== null && lastSurface !== null && reportedSurfaceChannel === channel
      && (!readCaptureControlStatus || unsupportedCaptureStatus.has(channel)
        || sentCaptureStatus.get(channel) !== 'null');
  }
  // Presentation travels separately from the identifier-free status report.
  // Old local runtimes can reject the optional method without losing controls.
  let intentPublishing = false, nextIntentChannel: CompanionChannel | null = null;
  const sentIntents = new WeakMap<CompanionChannel, string>();
  const unsupportedIntent = new WeakSet<CompanionChannel>();
  function sendIntent(channel: CompanionChannel) {
    if ((!readFullPresentationIntent && !readCaptureControlStatus) || !channel) return;
    nextIntentChannel = channel;
    if (intentPublishing) return;
    intentPublishing = true;
    void (async () => {
      while (nextIntentChannel !== null) {
        const next = nextIntentChannel;
        nextIntentChannel = null;
        await publishCaptureStatus(next);
        await publishIntent(next);
      }
    })().catch(() => undefined).finally(() => {
      intentPublishing = false;
      if (nextIntentChannel !== null) sendIntent(nextIntentChannel);
    });
  }
  const sentCaptureStatus = new WeakMap<CompanionChannel, string>();
  const unsupportedCaptureStatus = new WeakSet<CompanionChannel>();
  async function publishCaptureStatus(channel: CompanionChannel) {
    if (!readCaptureControlStatus || channel !== controlChannel() || reportedSurfaceChannel !== channel
      || unsupportedCaptureStatus.has(channel)) return;
    const surface = lastSurface, revision = surfaceRevision;
    const status = await captureStatusFor(channel, surface);
    if (channel !== controlChannel() || reportedSurfaceChannel !== channel || surface !== lastSurface) return;
    const encoded = JSON.stringify(status);
    if (sentCaptureStatus.get(channel) === encoded) return;
    try {
      await channel.rpc('agent.capture-control.status', { status });
      if (!current(channel, revision) || reportedSurfaceChannel !== channel) return;
      const wasReady = controlReady();
      sentCaptureStatus.set(channel, encoded);
      if (wasReady !== controlReady()) notifySurfaces();
    } catch (error) {
      if (unsupported(error)) unsupportedCaptureStatus.add(channel);
    }
  }
  async function captureStatusFor(channel: CompanionChannel, surface: BrowserSurface | null) {
    if (!readCaptureControlStatus) return null;
    let status;
    try { status = await readCaptureControlStatus(channel.identity); } catch { status = null; }
    return status?.capture === surface?.capture ? status : null;
  }
  async function publishIntent(channel: CompanionChannel) {
    if (!readFullPresentationIntent || channel !== controlChannel() || reportedSurfaceChannel !== channel || unsupportedIntent.has(channel)) return;
    let intent: unknown = null;
    try {
      if (!lastSurface?.legal_review_required)
        intent = await readFullPresentationIntent(channel.identity.creator_account_id);
    } catch { /* An unavailable scope is not intent. */ }
    if (channel !== controlChannel() || reportedSurfaceChannel !== channel) return;
    // A changed legal report supersedes any choice read before it.
    if (lastSurface?.legal_review_required) intent = null;
    const encoded = JSON.stringify(intent);
    if ((sentIntents.get(channel) ?? 'null') === encoded) return;
    try {
      await channel.rpc('agent.presentation.intent', { full_intent: intent });
      sentIntents.set(channel, encoded);
    } catch (error) {
      if (unsupported(error)) unsupportedIntent.add(channel);
    }
  }
  async function sendSurface() {
    const channel = controlChannel();
    if (channel === null || lastSurface === null) return false;
    const surface = lastSurface, revision = surfaceRevision;
    try {
      if (readCaptureControlStatus && !unsupportedCaptureStatus.has(channel)) {
        const status = await captureStatusFor(channel, surface);
        if (!current(channel, revision)) return false;
        try {
          await channel.rpc('agent.capture-control.status', { surface, status });
          if (!current(channel, revision)) return false;
          sentCaptureStatus.set(channel, JSON.stringify(status));
        } catch (error) {
          if (!unsupported(error)) throw error;
          unsupportedCaptureStatus.add(channel);
          if (!current(channel, revision)) return false;
          await channel.rpc('agent.surface.report', surface);
        }
      } else {
        await channel.rpc('agent.surface.report', surface);
      }
      advertise(channel);
      if (current(channel, revision)) {
        const wasReady = controlReady();
        reportedSurfaceChannel = channel;
        if (!wasReady) notifySurfaces();
        sendIntent(channel);
      }
      return true;
    } catch {
      if (current(channel, revision) && reportedSurfaceChannel === channel) {
        reportedSurfaceChannel = null;
        notifySurfaces();
      }
      return false;
    }
  }
  function reportSurface(surface: BrowserSurface) {
    const encoded = JSON.stringify(surface);
    const changed = encoded !== lastSurfaceEncoded;
    const wasReady = controlReady();
    lastSurface = surface; lastSurfaceEncoded = encoded;
    const channel = controlChannel();
    if (changed) {
      surfaceRevision++;
      reportedSurfaceChannel = null;
      if (wasReady) notifySurfaces();
    }
    if (!changed && channel !== null && reportedSurfaceChannel === channel) { sendIntent(channel); return; }
    void sendSurface();
  }
  function activeAcknowledged() {
    const channel = controlChannel();
    return channel !== null && lastSurface?.capture === 'active' && reportedSurfaceChannel === channel
      && sentCaptureStatus.has(channel) && sentCaptureStatus.get(channel) !== 'null';
  }
  return { controlReady, activeAcknowledged, reportSurface, sendSurface };
}
