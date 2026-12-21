import { identifier } from './normalization.mts';
import { isRecord } from '../contracts/values.mts';

export function resolveUrl(input: unknown) {
  try {
    const value = typeof input === 'string' || input instanceof URL
      ? String(input) : isRecord(input) ? input.url : null;
    return typeof value === 'string' ? new URL(value, window.location.href) : null;
  } catch {
    return null;
  }
}

export function classifyPath(pathname: string) {
  if (/^\/api2\/v2\/(?:users\/me|init)\/?$/.test(pathname)) return 'identity';
  if (/^\/api2\/v2\/(?:chats|users\/[^/]+\/chats)\/?$/.test(pathname)) return 'chats';
  if (/^\/api2\/v2\/chats\/[^/]+\/messages\/?$/.test(pathname)) return 'messages';
  return null;
}

export function scopedApiUrl(input: unknown, origin: string) {
  const url = resolveUrl(input);
  return url?.origin === origin && url.pathname.startsWith('/api2/') ? url : null;
}

export function socketUrl(input: unknown) {
  const url = resolveUrl(input);
  return url?.protocol === 'wss:' && url.hostname === 'ws2.onlyfans.com' ? url : null;
}

export function contextChatId(pathname: string) {
  const match = /^\/api2\/v2\/chats\/([^/]+)\/messages\/?$/.exec(pathname);
  if (!match?.[1]) return null;
  try {
    return identifier(decodeURIComponent(match[1]));
  } catch {
    return identifier(match[1]);
  }
}

// Snapshot the method before the caller can mutate its options. Do not
// invoke a method getter a second time on the page's behalf.
export function fetchMethod(input: RequestInfo | URL, init?: RequestInit) {
  try {
    if (init != null && 'method' in init) {
      const method = Object.getOwnPropertyDescriptor(init, 'method');
      if (!method || !Object.hasOwn(method, 'value')) return null;
      if (method.value !== undefined) return typeof method.value === 'string' ? method.value.toUpperCase() : null;
    }
    if (typeof input === 'string' || input instanceof URL) return 'GET';
    return typeof Request === 'function' && input instanceof Request ? input.method : null;
  } catch {
    return null;
  }
}
