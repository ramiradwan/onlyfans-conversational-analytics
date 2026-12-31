import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { strToU8, zipSync } from 'fflate';

import { describePackageChange } from '../qualification/compare-package.mjs';

const MANIFEST = {
  version: '1.0.9',
  permissions: ['storage'],
  optional_permissions: [],
  host_permissions: ['https://a.example/*'],
};

function archive({ manifest, connector = 'connector@1.0.0', ...files } = {}) {
  const entries = {
    'manifest.json': JSON.stringify({ ...MANIFEST, ...manifest }),
    'build-meta.json': JSON.stringify({ signer: connector }),
    'setup.css': 'one\ntwo\nthree\n',
    ...files,
  };
  return zipSync(Object.fromEntries(Object.entries(entries)
    .map(([name, content]) => [name, typeof content === 'string' ? strToU8(content) : content])));
}

async function describe(before, after, released = true) {
  const work = await mkdtemp(path.join(tmpdir(), 'ofca-compare-test-'));
  try {
    const zips = { before: path.join(work, 'before.zip'), after: path.join(work, 'after.zip') };
    await writeFile(zips.before, archive(before));
    await writeFile(zips.after, archive(after));
    return await describePackageChange({ ...zips, work, comparedWith: 'the old package', released });
  } finally {
    await rm(work, { force: true, recursive: true });
  }
}

test('an unchanged package needs one sentence', async () => {
  assert.equal(await describe({}, {}), 'The package is the same as the old package.\n');
});

test('changed, added, removed and binary files are listed with their lines and the totals', async () => {
  const report = await describe(
    { 'old.js': 'a\nb\n', 'icons/icon.png': new Uint8Array([0, 1]) },
    { 'new.js': 'a\nb\n', 'icons/icon.png': new Uint8Array([0, 2]), 'setup.css': 'one\n2\nthree\nfour\n' },
  );
  assert.equal(report, [
    'Compared with the old package. Files changed: 4. Lines added: 4. Lines removed: 3.',
    '',
    '- icons/icon.png: binary',
    '- new.js: +2 -0, new file',
    '- old.js: +0 -2, removed file',
    '- setup.css: +2 -1',
    '',
    'The version number is 1.0.9 and the released one is 1.0.9. It must go up before this package is sent for review.',
    '',
  ].join('\n'));
});

test('a change of line endings counts as a change under any git settings', async () => {
  const folder = await mkdtemp(path.join(tmpdir(), 'ofca-compare-git-'));
  const attributes = path.join(folder, 'attributes');
  const settings = {
    GIT_CONFIG_COUNT: '2',
    GIT_CONFIG_KEY_0: 'core.autocrlf',
    GIT_CONFIG_VALUE_0: 'true',
    GIT_CONFIG_KEY_1: 'core.attributesFile',
    GIT_CONFIG_VALUE_1: attributes,
  };
  try {
    await writeFile(attributes, '* text=auto\n');
    Object.assign(process.env, settings);
    assert.match(await describe({}, { 'setup.css': 'one\r\ntwo\r\nthree\r\n' }), /^- setup\.css: \+3 -3$/mu);
  } finally {
    for (const name of Object.keys(settings)) delete process.env[name];
    await rm(folder, { force: true, recursive: true });
  }
});

test('every manifest entry that differs is shown, except the development key', async () => {
  const report = await describe(
    { manifest: { key: 'development', name: 'Old', description: 'Same' } },
    { manifest: { description: 'Same', options_ui: { page: 'options.html' }, name: 'New' } },
  );
  assert.deepEqual(report.match(/^Manifest changes:\n\n(?<entries>(?:- .+\n)+)/mu).groups.entries.trim().split('\n'), [
    '- name: `"Old"` -> `"New"`',
    '- options_ui: `none` -> `{"page":"options.html"}`',
  ]);
});

test('only a new required permission or host says that users must accept it', async () => {
  const required = /^New required .*$/gmu;
  const report = await describe({}, {
    manifest: { permissions: ['storage', 'idle'], host_permissions: ['https://a.example/*', 'https://b.example/*'] },
  });
  assert.deepEqual(report.match(required), [
    'New required permission: `idle`. The browser can stop the extension until each user accepts it.',
    'New required host: `https://b.example/*`. The browser can stop the extension until each user accepts it.',
  ]);
  const optional = await describe({ manifest: { permissions: ['storage', 'idle'] } }, {
    manifest: { optional_permissions: ['idle'], optional_host_permissions: ['https://b.example/*'] },
  });
  assert.match(optional, /^- optional_permissions: `\[\]` -> `\["idle"\]`$/mu);
  assert.equal(optional.match(required), null);
});

test('the connector release is named only when it changed', async () => {
  assert.match(await describe({}, { connector: 'connector@1.1.0' }),
    /^Connector release: `connector@1\.0\.0` -> `connector@1\.1\.0`$/mu);
  assert.doesNotMatch(await describe({}, { 'setup.css': '' }), /Connector/u);
});

test('a changed package needs a number above the released one', async () => {
  for (const [version, mustRise] of [['1.0.8', true], ['1.0.10', false], ['1.1.0', false]]) {
    const report = await describe({}, { manifest: { version } });
    assert.ok(report.includes(`- version: \`"1.0.9"\` -> \`"${version}"\``), report);
    assert.equal(report.includes(`The version number is ${version} and the released one is 1.0.9. It must go up`), mustRise, report);
  }
  assert.doesNotMatch(await describe({}, { 'setup.css': '' }, false), /The version number/u);
});
