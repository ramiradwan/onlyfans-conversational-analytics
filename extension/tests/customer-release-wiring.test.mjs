import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';

const client = await readFile(new URL('../ui/surface-client.mts', import.meta.url), 'utf8');
const packageDocument = JSON.parse(await readFile(new URL('../package.json', import.meta.url), 'utf8'));

test('extension desktop installer action is sourced from release-owned customer config', () => {
  assert.match(client, /import \{ customerReleaseConfig \} from ['"]\.\.\/runtime\/customer-release-config\.mts['"]/);
  assert.match(client, /desktop_app_download_url:\s*customerReleaseConfig\.desktop_app_download_url/);
  assert.doesNotMatch(client, /candidate\.desktop_app_download_url/);
});

test('Chrome packaging uses the public path and emits the review report', () => {
  assert.equal(
    packageDocument.scripts['package:chrome'],
    'node build.mjs --package --review-report',
  );
  assert.equal(
    packageDocument.scripts['verify:customer-release'],
    'node qualification/customer-release-gate.mjs',
  );
});
