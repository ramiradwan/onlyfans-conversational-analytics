import assert from 'node:assert/strict';
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';

import { extractAuditedArchive } from './archive-entries.mjs';
import { buildPackage, EXTENSION_ROOT, run } from './build-package.mjs';
import { comparison, inventory } from './comparison-inventory.mjs';

async function readJson(...parts) {
  return JSON.parse(await readFile(path.join(...parts), 'utf8'));
}

/**
 * Describes how the ZIP `after` differs from the ZIP `before`. Unpacks them into `before` and `after` in `work`.
 * Only a comparison with the `released` package says whether the version number has to go up.
 */
export async function describePackageChange({ before, after, work, comparedWith, released, signal }) {
  await extractAuditedArchive(await readFile(before), path.join(work, 'before'));
  await extractAuditedArchive(await readFile(after), path.join(work, 'after'));
  // The git settings of whoever runs this could hide a change of line endings.
  const numstat = await run('git', [
    '-c', 'core.autocrlf=false', '-c', 'core.attributesFile=',
    'diff', '--no-index', '--no-renames', '--numstat', '-z', 'before', 'after',
  ], { cwd: work, capture: true, accept: [0, 1], signal });
  if (numstat === '') return `The package is the same as ${comparedWith}.\n`;

  const files = [...numstat.matchAll(/(\d+|-)\t(\d+|-)\t\0([^\0]+)\0([^\0]+)\0/gu)];
  const total = (column) => files.reduce((sum, file) => sum + (Number(file[column]) || 0), 0);
  const fileLines = files.map(([, added, removed, from, to]) => {
    const name = (to === '/dev/null' ? from : to).replace(/^(?:before|after)\//u, '');
    const lines = added === '-' ? 'binary' : `+${added} -${removed}`;
    if (from === '/dev/null') return `- ${name}: ${lines}, new file`;
    if (to === '/dev/null') return `- ${name}: ${lines}, removed file`;
    return `- ${name}: ${lines}`;
  });

  const oldManifest = await readJson(work, 'before', 'manifest.json');
  const manifest = await readJson(work, 'after', 'manifest.json');
  const manifestLines = [...new Set([...Object.keys(oldManifest), ...Object.keys(manifest)])]
    .filter((name) => name !== 'key') // The development key is not part of a store package.
    .map((name) => [name, JSON.stringify(oldManifest[name]) ?? 'none', JSON.stringify(manifest[name]) ?? 'none'])
    .filter(([, oldValue, value]) => oldValue !== value)
    .map(([name, oldValue, value]) => `- ${name}: \`${oldValue}\` -> \`${value}\``);
  const newlyRequired = (entry, label) => (manifest[entry] ?? [])
    .filter((value) => !(oldManifest[entry] ?? []).includes(value))
    .map((value) => `New required ${label}: \`${value}\`. The browser can stop the extension until each user accepts it.`);

  const { signer: oldConnector } = await readJson(work, 'before', 'build-meta.json');
  const { signer: connector } = await readJson(work, 'after', 'build-meta.json');
  const higher = manifest.version.localeCompare(oldManifest.version, 'en', { numeric: true }) > 0;

  return `${[
    `Compared with ${comparedWith}. Files changed: ${files.length}. Lines added: ${total(1)}. Lines removed: ${total(2)}.`,
    fileLines.join('\n'),
    manifestLines.length > 0 && ['Manifest changes:', '', ...manifestLines].join('\n'),
    ...newlyRequired('permissions', 'permission'),
    ...newlyRequired('host_permissions', 'host'),
    connector !== oldConnector && `Connector release: \`${oldConnector}\` -> \`${connector}\``,
    released && !higher && `The version number is ${manifest.version} and the released one is ${oldManifest.version}. `
      + 'It must go up before this package is sent for review.',
  ].filter(Boolean).join('\n\n')}\n`;
}

async function main() {
  const { values: { from, inventory: output } } = parseArgs({
    options: { from: { type: 'string' }, inventory: { type: 'string' } },
  });
  if (output !== undefined) assert.ok(output && from === undefined, 'inventory requires the released baseline');
  const record = await readJson(EXTENSION_ROOT, 'released-package.json');
  const revision = from ?? record.source_revision;
  const npmCli = process.env.npm_execpath;
  assert.ok(npmCli, 'compare:package must run through npm so the npm CLI is known');

  const interrupted = new AbortController();
  for (const name of ['SIGINT', 'SIGTERM', 'SIGHUP', 'SIGBREAK']) process.on(name, () => interrupted.abort());
  const options = { capture: true, signal: interrupted.signal };
  const git = (...args) => run('git', args, options);
  const head = await git('rev-parse', 'HEAD');
  if (output) {
    assert.match(revision, /^[0-9a-f]{40}$/u);
    await git('merge-base', '--is-ancestor', revision, head);
    assert.equal(await git('status', '--porcelain'), '', 'inventory requires a clean checkout');
  }

  // build.mjs starts only when its path is the real one. A temporary folder can have a short or linked path.
  const work = await realpath(await mkdtemp(path.join(os.tmpdir(), 'ofca-compare-')));
  try {
    const tree = path.join(work, 'tree');
    const oldExtension = path.join(tree, 'extension');
    await mkdir(tree);
    await run('git', [`--work-tree=${tree}`, 'read-tree', '-m', '-u', revision], {
      ...options, env: { ...process.env, GIT_INDEX_FILE: path.join(work, 'index') },
    });
    if (from === undefined) {
      const { version } = await readJson(oldExtension, 'manifest.json');
      assert.equal(version, record.version,
        `released-package.json names version ${record.version}, but its revision has version ${version}`);
    }
    const install = cwd => run(process.execPath, [npmCli, 'ci', '--ignore-scripts', '--no-audit', '--no-fund'],
      { ...options, cwd });
    await install(oldExtension);

    const fixtures = path.join(EXTENSION_ROOT, 'tests', 'fixtures');
    const inputs = [
      '--qualification',
      `--customer-release-config=${path.join(fixtures, 'customer-release.synthetic.json')}`,
      `--legal-release-bindings=${path.join(fixtures, 'legal-instrument-bindings.synthetic.json')}`,
      '--privacy-policy-url=https://legal-evidence.example.com/legal/privacy',
      ...(output ? ['--review-report'] : []),
    ];
    const before = await buildPackage(oldExtension, path.join(work, 'before-build'), inputs, options);
    const after = await buildPackage(EXTENSION_ROOT, path.join(work, 'after-build'), inputs, options);
    process.stdout.write(await describePackageChange({
      before, after,
      work,
      comparedWith: from === undefined
        ? `the released package ${record.version} (${revision.slice(0, 8)})` : `the package from ${from}`,
      released: from === undefined,
      signal: interrupted.signal,
    }));
    if (output) {
      await install(path.join(tree, 'frontend'));
      const report = comparison({
        product: head, tree: await git('rev-parse', head + '^{tree}'), baseline: revision,
        before: await inventory(tree, before, interrupted.signal),
        after: await inventory(path.dirname(EXTENSION_ROOT), after, interrupted.signal),
      });
      assert.equal(await git('rev-parse', 'HEAD'), head, 'source changed while comparing');
      assert.equal(await git('status', '--porcelain'), '', 'checkout changed while comparing');
      await writeFile(output, JSON.stringify(report) + '\n', { flag: 'wx' });
    }
  } finally {
    // On Windows a program file stays locked for a moment after its process was stopped.
    await rm(work, { force: true, recursive: true, maxRetries: 10, retryDelay: 200 });
  }
}

const invokedDirectly = process.argv[1] !== undefined
  && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (invokedDirectly) {
  await main().catch((error) => {
    process.stderr.write(`The packages could not be compared. ${error.message}\n`);
    process.exitCode = 1;
  });
}
