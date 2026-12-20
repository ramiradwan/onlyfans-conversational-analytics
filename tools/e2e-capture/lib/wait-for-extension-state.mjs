import { buildWorkerRecoveryDiagnostic } from './stable-connection-diagnostic.mjs';

export function createExtensionStateWait({ expect, extensionState }) {
  return async function waitForExtensionState(worker, predicate, message, { timeoutMs = 20_000 } = {}) {
    let latest = null;
    try {
      await expect.poll(async () => {
        latest = await extensionState(worker);
        return predicate(latest);
      }, { message, timeout: timeoutMs }).toBe(true);
    } catch {
      throw new Error(`${message}\nworker-recovery-diagnostic: ${JSON.stringify(buildWorkerRecoveryDiagnostic(latest))}`);
    }
    return latest;
  };
}
