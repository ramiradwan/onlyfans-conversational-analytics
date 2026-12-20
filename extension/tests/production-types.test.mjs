import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { join, relative, resolve, sep } from 'node:path';
import test from 'node:test';
import ts from 'typescript';

const root = resolve(import.meta.dirname, '..');
const tooling = new Set([
  'build.mjs', 'eslint.config.mjs', '.dependency-cruiser.cjs',
  'crypto/snow/build.mjs', 'crypto/snow/build-inputs.mjs',
]);
const excluded = new Set(['dist', 'qa', 'qualification', 'test-fixtures', 'tests', 'vendor', 'node_modules']);

function* productionSources(dir = root) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name);
    const name = relative(root, path).split(sep).join('/');
    if (entry.isDirectory()) {
      if (!excluded.has(name)) yield* productionSources(path);
    } else if (/\.[cm]?[jt]s$/.test(name) && !tooling.has(name)) {
      yield name;
    }
  }
}

test('first-party browser code moves only toward strict TypeScript', () => {
  const sources = [...productionSources()].sort();
  const legacy = JSON.parse(readFileSync(join(root, 'qualification/legacy-sources.json'), 'utf8'));
  assert.deepEqual(sources.filter(name => name.endsWith('js')), legacy,
    'Write new production modules in TypeScript. Remove converted files from the legacy inventory.');
  const config = ts.readConfigFile(join(root, 'tsconfig.json'), ts.sys.readFile);
  const project = ts.parseJsonConfigFileContent(config.config, ts.sys, root);
  assert.deepEqual(project.errors, []);
  assert.equal(project.options.strict, true);
  const included = new Set(project.fileNames.map(path => relative(root, path).split(sep).join('/')));
  for (const file of sources.filter(name => name.endsWith('ts'))) {
    assert.ok(included.has(file), file + ' must be checked by tsc');
  }
});
