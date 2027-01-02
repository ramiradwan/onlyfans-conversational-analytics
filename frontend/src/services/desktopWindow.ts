/** Window presentation only; this cannot authorize a browser or setup operation. */
export async function syncDesktopAppearance(mode: 'light' | 'dark' | 'system'): Promise<void> {
  const host = globalThis as typeof globalThis & {
    __TAURI__?: { core?: { invoke(command: string, args: { action: string }): Promise<unknown> } };
  };
  await host.__TAURI__?.core?.invoke('desktop_window', { action: 'appearance_' + mode });
}

/** The version that Windows shows for the app, and the last entries of its failure record. Null in an ordinary browser. */
export async function desktopDetails(): Promise<{ version: string; entries: string[] } | null> {
  const host = globalThis as typeof globalThis & {
    __TAURI__?: { core?: { invoke(command: string, args: { action: string }): Promise<unknown> } };
  };
  try {
    const details = await host.__TAURI__?.core?.invoke('desktop_window', { action: 'details' }) as { version?: unknown; entries?: unknown } | undefined;
    return typeof details?.version === 'string' && Array.isArray(details.entries)
      ? { version: details.version, entries: details.entries.map(String) } : null;
  } catch { return null; }
}

export async function focusDesktopWindow(): Promise<void> {
  const host = globalThis as typeof globalThis & {
    __TAURI__?: { core?: { invoke(command: string, args: { action: string }): Promise<unknown> } };
  };
  await host.__TAURI__?.core?.invoke('desktop_window', { action: 'focus' });
}
