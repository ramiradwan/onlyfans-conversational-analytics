import { isId } from '../contracts/workspace.mts';

export const NATIVE_LAUNCH_KEY = 'onboarding_native_launch_v1';
export const NATIVE_LAUNCH_TTL_MS = 10 * 60 * 1000;

export function workspaceAppLink(journeyId: string) {
  if (!isId(journeyId)) throw Error('workspace_reference_invalid');
  return `ofca://onboarding/?journey=${journeyId}`;
}
