import { PAGE_CONTROL_VERSION } from '../../extension/capture/envelopes.mts';

export async function confirmFullDocument(page) {
  await page.evaluate(version => {
    for (const action of ['resume', 'refresh_identity']) {
      window.postMessage({ type: 'ofca.capture.control', version, action }, location.origin);
    }
  }, PAGE_CONTROL_VERSION);
}
