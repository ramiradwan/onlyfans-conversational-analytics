import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, posix, win32 } from 'node:path';
import { DYNAMIC_GROUPS_V2, FRESHNESS_GROUP_V2, generateInventory, inventoryBytes, validateDynamicPartition } from './inventory.mjs';
import { DYNAMIC_VIEWS, dynamicCases } from '../dynamic-matrix.mjs';
import { assertSafeCaptureOutput, CaptureRecorder, parseCaptureOptions, sourceIdentity } from './recording.mjs';

const source = { source_commit: 'a'.repeat(40), workflow_run_id: 'local', run_attempt: 1 };
const inventory = generateInventory();

test('output safety admits a separate Windows drive while refusing repository ancestors and all drive/share roots', () => {
  const repository = 'C:/workspace/product';
  for (const output of ['C:/workspace/product', 'c:/WORKSPACE/PRODUCT', 'C:/workspace', 'C:/', 'D:/', 'C:/workspace/product/..', '\\\\server\\share\\']) {
    assert.throws(() => assertSafeCaptureOutput(output, repository, win32), /unsafe_output_directory/);
  }
  for (const output of ['D:/scratch/visual-run', 'C:/scratch/visual-run', 'C:/workspace/product/output', 'C:/workspace/product-other', '\\\\server\\share\\visual-run']) {
    assert.doesNotThrow(() => assertSafeCaptureOutput(output, repository, win32));
  }
  for (const output of ['/', '/workspace', '/workspace/product', '/workspace/product/..']) {
    assert.throws(() => assertSafeCaptureOutput(output, '/workspace/product', posix), /unsafe_output_directory/);
  }
  for (const output of ['/scratch/visual-run', '/workspace/product/output', '/workspace/product-other']) {
    assert.doesNotThrow(() => assertSafeCaptureOutput(output, '/workspace/product', posix));
  }
});

test('independent inventory keeps whole page sequences and covers all groups without overlap', () => {
  const dynamic = inventory.cases.filter(value => value.kind === 'dynamic');
  const remaining = inventory.cases.filter(value => value.group === 'remaining');
  const freshnessCases = inventory.cases.filter(value => value.kind === 'freshness');
  assert.equal(dynamic.length + freshnessCases.length + remaining.length, inventory.cases.length);
  assert.equal(new Set(inventory.cases.map(value => value.id)).size, inventory.cases.length);
  assert.deepEqual(new Set(dynamic.map(value => value.kind)), new Set(['dynamic']));
  assert.deepEqual(new Set(remaining.map(value => value.kind)), new Set(['ordinary', 'review', 'static']));
  const home = dynamic.find(value => value.configuration.view === 'home' && value.configuration.width === 390);
  assert.equal(home.observations.filter(value => value === 'snapshot:fresh').length, 2);
  assert(home.observations.includes('protocol:unauthorized:false'));
  assert.equal(freshnessCases.length, 16); assert(freshnessCases.every(value => value.group === FRESHNESS_GROUP_V2));
  const [freshness] = freshnessCases;
  const edges = freshness.observations.filter(value => value.startsWith('edge:'));
  const overlays = freshness.observations.filter(value => value.startsWith('overlay:'));
  // Every ordered pair of distinct statuses, plus seven extra overlays for timing and bridge state.
  const statuses = 21;
  assert.equal(new Set(edges).size, statuses * (statuses - 1));
  assert.equal(new Set(overlays).size, statuses + 7);
  for (const edge of edges) {
    const [, from, to] = edge.split(':');
    assert(edges.includes(`edge:${to}:${from}`));
  }
});

test('group mode refuses partial filters while bare local reproduction remains available', () => {
  for (const group of ['all', 'dynamic-a', 'dynamic-b', 'remaining']) for (const variable of ['VISUAL_CAPTURE_ONLY', 'STATIC_SURFACE_ONLY']) {
    assert.throws(() => parseCaptureOptions(['out', '--stage-group', group], { [variable]: 'home' }), /partial_filter_refused/);
  }
  assert.equal(parseCaptureOptions(['out'], { VISUAL_CAPTURE_ONLY: 'home' }).partial, true);
  assert.throws(() => parseCaptureOptions(['out', '--stage-group', 'unknown'], {}));
  assert.throws(() => parseCaptureOptions(['out', '--workers', '8'], {}));
});

test('equal counts cannot substitute for exact transitions including duplicates and order', () => {
  const definition = inventory.cases.find(value => value.kind === 'dynamic' && value.configuration.view === 'home');
  for (const alter of [
    values => { [values[0], values[1]] = [values[1], values[0]]; },
    values => { values[values.indexOf('snapshot:fresh')] = 'snapshot:populated'; },
  ]) {
    const recorder = new CaptureRecorder({ group: 'dynamic-b', source });
    const finish = recorder.begin(definition.id, definition.configuration);
    const observations = [...definition.observations]; alter(observations);
    finish({ outcome: 'passed', observations, files: definition.files });
    assert.equal(recorder.records.get(definition.id).outcome, 'failed');
  }
});

test('only observed starts and terminals enter restricted metadata; private extras never leave it', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'visual-ci-recording-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  let now = 0;
  const recorder = new CaptureRecorder({ group: 'dynamic-b', source, clock: () => now });
  const [first, second] = inventory.cases.filter(value => value.group === 'dynamic-b');
  const finish = recorder.begin(first.id, first.configuration);
  finish({ outcome: 'passed', observations: [...first.observations, 'private-sentinel'], files: ['private-sentinel.txt'] });
  recorder.begin(second.id, second.configuration);
  assert.throws(() => recorder.begin('private-sentinel', {}), /invalid_case_start/);
  assert.throws(() => recorder.begin(first.id, first.configuration), /invalid_case_start/);
  assert.throws(() => finish({}), /duplicate_case_terminal/);
  now = 60_000;
  // Four three-width and six two-width surfaces, each with 2 themes, font
  // scales and motion modes. The retired provisioning surface adds no cases.
  assert.match(recorder.progress('dynamic'), /elapsed_seconds=60 selected=112 completed=1$/);
  await recorder.writeInventory(directory);
  const receipt = await recorder.finish(directory, { exitCode: 1, phaseTimings: { dynamic: 60 } });
  assert.equal(receipt.complete, false); assert.equal(receipt.cases.length, 2);
  assert.deepEqual(new Set(receipt.cases.map(value => value.outcome)), new Set(['failed', 'incomplete']));
  assert.doesNotMatch(await readFile(join(directory, 'capture-ci.json'), 'utf8'), /private-sentinel/);
  assert.throws(() => recorder.progress('private-sentinel'), /invalid_phase/);
});

test('receipt provenance must resolve actual HEAD even with an expected revision', () => {
  let reads = 0;
  const head = () => { reads += 1; return source.source_commit; };
  assert.equal(sourceIdentity({ PRODUCT_SHA: source.source_commit }, '.', head).source_commit, source.source_commit);
  assert.throws(() => sourceIdentity({ PRODUCT_SHA: 'b'.repeat(40) }, '.', head), /invalid_provenance/);
  assert.equal(reads, 2);
});

test('observer diagnostics retain closed failure metadata without changing case outcome rules', () => {
  const definition = inventory.cases.find(value => value.kind === 'dynamic' && value.configuration.view === 'setup');
  const diagnostic = { code: 'required_region_missing_at_first_surface', phase: 'first_surface', region: 'extension-stage' };
  const recorder = new CaptureRecorder({ group: 'dynamic-b', source });
  recorder.begin(definition.id, definition.configuration)({ outcome: 'failed', observations: definition.observations,
    files: definition.files, observerDiagnostics: [diagnostic], error: 'PRIVATE-error' });
  diagnostic.region = 'PRIVATE-mutated';
  const record = recorder.records.get(definition.id);
  assert.equal(record.outcome, 'failed');
  assert.equal(record.observer_diagnostics[0].region, 'extension-stage');
  assert(!JSON.stringify(record).includes('PRIVATE'));
  const success = new CaptureRecorder({ group: 'dynamic-b', source });
  success.begin(definition.id, definition.configuration)({ outcome: 'passed', observations: definition.observations, files: definition.files });
  assert.equal(success.records.get(definition.id).outcome, 'passed');
  assert(!('observer_diagnostics' in success.records.get(definition.id)));
  const invalid = new CaptureRecorder({ group: 'dynamic-b', source });
  assert.throws(() => invalid.begin(definition.id, definition.configuration)({ outcome: 'passed', observations: definition.observations,
    files: definition.files, observerDiagnostics: [{ code: 'observer_read_failed', phase: 'observer_read', region: null }] }), /invalid_observer_diagnostics/);
  assert.equal(invalid.records.get(definition.id).outcome, 'incomplete');
});


test('candidate v2 preserves all existing case identities, observations and files', () => {
  const candidate = generateInventory({ layout: 'visual-v2' });
  const { cases, shared_files, ...metadata } = candidate;
  const { cases: previous, shared_files: previousShared, ...previousMetadata } = generateInventory({ layout: 'visual-v1' });
  assert.deepEqual(metadata, previousMetadata);
  assert.deepEqual(cases.map(({ group, ...value }) => value), previous.map(({ group, ...value }) => value));
  assert.deepEqual(cases.filter(value => value.group === 'remaining'),
    previous.filter(value => value.group === 'remaining' && value.kind !== 'freshness'));
  assert.deepEqual(shared_files.remaining, ['manifest.json']);
  for (const [group, views] of Object.entries(DYNAMIC_GROUPS_V2)) {
    assert.deepEqual(shared_files[group], [...previousShared.dynamic, ...(group === FRESHNESS_GROUP_V2 ? ['freshness-transitions.json'] : [])]);
    const actual = cases.filter(value => value.group === group && value.kind !== 'freshness');
    assert.deepEqual(actual.map(value => value.configuration), dynamicCases(DYNAMIC_VIEWS.filter(view => views.includes(view))));
    assert(actual.every(value => value.kind === 'dynamic'));
  }
  assert.equal(cases.filter(value => value.group === 'dynamic-a').length, 88);
  assert.equal(cases.filter(value => value.group === 'dynamic-b').length, 112);
  assert.equal(inventoryBytes(), inventoryBytes({ layout: 'visual-v2' }));
  assert.throws(() => generateInventory({ layout: 'unknown' }), /invalid_inventory_layout/);
});

test('candidate dynamic partition rejects missing, duplicate and unknown views', () => {
  const a = [...DYNAMIC_GROUPS_V2['dynamic-a']], b = [...DYNAMIC_GROUPS_V2['dynamic-b']];
  for (const groups of [
    { 'dynamic-a': a.slice(1), 'dynamic-b': b },
    { 'dynamic-a': a, 'dynamic-b': [...b, a[0]] },
    { 'dynamic-a': ['unknown', ...a.slice(1)], 'dynamic-b': b },
    { 'dynamic-a': [], 'dynamic-b': [...a, ...b] },
    { 'dynamic-a': a, 'dynamic-b': b, extra: [] },
  ]) assert.throws(() => validateDynamicPartition(groups), /invalid_dynamic_partition/);
  assert.throws(() => validateDynamicPartition(DYNAMIC_GROUPS_V2, [...DYNAMIC_VIEWS, 'new-view']), /invalid_dynamic_partition/);
});
