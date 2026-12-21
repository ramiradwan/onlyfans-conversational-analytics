import { ONLYFANS_ORIGIN_PATTERN } from '../contracts/browser.mts';

export function requiredOriginsForMode(mode: string) {
  return mode === 'preview' || mode === 'full' ? [ONLYFANS_ORIGIN_PATTERN] : [];
}
