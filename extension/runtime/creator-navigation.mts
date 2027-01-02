import { ONLYFANS_ORIGIN_PATTERN } from '../contracts/browser.mts';

const creatorOpens = new WeakMap<typeof chrome, Promise<void>>();
export function openCreatorAccount(chromeApi = globalThis.chrome) {
  // All callers in one worker share a single query/create operation.
  const current = creatorOpens.get(chromeApi);
  if (current) return current;
  const opening = focusOrOpenCreatorAccount(chromeApi).finally(() => {
    if (creatorOpens.get(chromeApi) === opening) creatorOpens.delete(chromeApi);
  });
  creatorOpens.set(chromeApi, opening);
  return opening;
}

export async function bringForward(chromeApi: typeof chrome, tab: chrome.tabs.Tab | undefined) {
  if (tab?.id === undefined || !Number.isInteger(tab.id)) return false;
  try {
    await chromeApi.tabs.update(tab.id, { active: true });
    if (Number.isInteger(tab.windowId)) await chromeApi.windows?.update?.(tab.windowId, { focused: true });
  } catch {}
  return true;
}

async function focusOrOpenCreatorAccount(chromeApi: typeof chrome) {
  let tabs;
  try { tabs = await chromeApi.tabs.query({ url: [ONLYFANS_ORIGIN_PATTERN] }); } catch { return; }
  if (await bringForward(chromeApi, tabs.find((candidate) => candidate.active === true) ?? tabs[0])) return;
  await chromeApi.tabs.create({ url: 'https://onlyfans.com/', pinned: true, active: false });
}
