import {
  ONLYFANS_ORIGIN_PATTERN,
  UI_HISTORY_CHOICE_MESSAGE_TYPE,
  UI_TRANSITION_MESSAGE_TYPE,
} from '../contracts/browser.mts';
import { requiredOriginsForMode } from '../runtime/permission-recovery.mts';
import { isRecord } from '../contracts/values.mts';
import { canControlCapture } from './presentation.mts';
import { NoticeError, send, type SurfaceModel } from './surface-client.mts';

export async function requestAnalyticsAccess(mode: string | null | undefined) {
  const origins = requiredOriginsForMode(mode ?? '');
  if (!origins.length) throw new NoticeError('Choose an analytics mode in setup first.');
  const granted = await chrome.permissions.request({ origins });
  if (!granted) throw new NoticeError('Site access was not allowed.');
}
export async function transition(mode: 'pause' | 'resume' | 'revoked', model: SurfaceModel) {
  if (mode !== 'revoked' && !canControlCapture(model)) throw new NoticeError('That did not complete.');
  if (mode === 'resume') {
    if (!model.legal?.configured || model.legal.requires_reauthorization) throw new NoticeError('Review the changes in setup before restarting analytics.');
    await requestAnalyticsAccess(model.status?.consent.resume_mode);
  }
  return send({ type: UI_TRANSITION_MESSAGE_TYPE, mode });
}
export async function restoreAccess(model: SurfaceModel) {
  const mode = model.status?.consent.mode;
  await requestAnalyticsAccess(mode);
  return send({ type: UI_TRANSITION_MESSAGE_TYPE, mode });
}
export async function allowHistory(displayedRevision: string | null | undefined) {
  const current = await send({ type: UI_HISTORY_CHOICE_MESSAGE_TYPE });
  if (!displayedRevision || !isRecord(current) || current.revision !== displayedRevision) {
    throw new NoticeError('Check your message history setting in the desktop app.');
  }
  const granted = await chrome.permissions.request({ permissions: ['webRequest'], origins: [ONLYFANS_ORIGIN_PATTERN] });
  if (!granted) throw new NoticeError('Message history access was not allowed.');
}
