import { ONLYFANS_ORIGIN_PATTERN } from '../contracts/browser.mts';

export function requiredOriginsForMode(mode) {
  if (mode === 'preview') return [ONLYFANS_ORIGIN_PATTERN];
  if (mode === 'full') return [ONLYFANS_ORIGIN_PATTERN];
  return [];
}
