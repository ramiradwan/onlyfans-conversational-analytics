import assert from 'node:assert/strict';
import test from 'node:test';
import { createSetupWorkspace, sameAdmission } from '../ui/setup-choice.mts';
import { fullReviewIntent } from '../runtime/onboarding-full-intent.mts';
import { id, payload } from '../test-fixtures/browser-task.mjs';

const choice = { mode: 'full', stage: 'review' };
function snapshot(generation = 1) {
  return {
    generation, browser_task: null, desktop_adopted: false, full_review_intent: null,
    record: { version: 1, route: 'extension', journey_id: id(2),
      draft_scope: { scope_id: id(7), disclosure_bundle_id: 'a'.repeat(64) },
      draft: { terms_checked: true, risk_checked: false, choice: null } },
  };
}

function workspace(send) {
  return createSetupWorkspace({ scoped: true, send, changed() {} });
}

test('reads cannot replace a newer setup or revive a retired page', async () => {
  const reads = [];
  const page = workspace(() => new Promise(resolve => reads.push(resolve)));
  const stale = page.load();
  const current = page.load();
  reads[1](snapshot(2));
  await current;
  reads[0](snapshot(1));
  await stale;
  assert.equal(page.state.snapshot.generation, 2);
  const late = page.load();
  page.stop();
  reads[2](snapshot(3));
  await late;
  assert.equal(page.state.snapshot.generation, 2);
});

test('one scoped choice and its explicit presentation request are written together', async () => {
  const calls = [];
  const page = workspace(async message => {
    calls.push(message);
    const next = snapshot(calls.length);
    if (message.action === 'save_draft') {
      next.record.draft = structuredClone(message.draft);
      page.changedRecord({ generation: next.generation, record: next.record });
    }
    return next;
  });
  await page.load();
  assert.equal(await page.save({ choice, requested: true }), true);
  assert.deepEqual(calls.map(call => call.action), ['snapshot', 'save_draft']);
  assert.deepEqual(calls[1].draft, { terms_checked: true, risk_checked: false, choice });
  assert.equal(calls[1].scope_id, id(7));
  assert.equal(calls[1].generation, 1);
  assert.equal(calls[1].requested, true);
  assert.deepEqual(page.state.choice, choice);
});

for (const mismatch of ['journey', 'creator', 'disclosure', 'generation']) {
  test(`a different ${mismatch} cannot receive an unconfirmed draft or authorize the old browser task`, async () => {
    const old = snapshot();
    const next = structuredClone(old);
    if (mismatch === 'journey') next.record.journey_id = id(41);
    if (mismatch === 'creator') next.record.draft_scope.scope_id = id(42);
    if (mismatch === 'disclosure') next.record.draft_scope.disclosure_bundle_id = 'b'.repeat(64);
    if (mismatch === 'generation') next.generation++;
    const messages = [];
    const page = workspace(async message => {
      messages.push(message.action);
      if (message.action === 'save_draft') throw Error('workspace_write_unconfirmed');
      return messages.length === 1 ? old : next;
    });
    await page.load();
    assert.equal(await page.save({ choice, requested: true }), false);
    assert.equal(page.state.choice, null);
    assert.equal(page.state.issue, 'stale');
    assert.equal(await page.retry(), false);
    assert.deepEqual(messages, ['snapshot', 'save_draft', 'snapshot']);
    old.browser_task = { task: payload().task, draft_scope: old.record.draft_scope };
    next.browser_task = old.browser_task;
    assert.equal(sameAdmission(old, next), false);
  });
}

test('an unconfirmed draft is retryable only by an explicit action after an unchanged read', async () => {
  let writes = 0;
  const page = workspace(async message => {
    if (message.action === 'snapshot') return snapshot();
    if (++writes === 1) throw Error('workspace_write_unconfirmed');
    const next = snapshot(2);
    next.record.draft = message.draft;
    return next;
  });
  await page.load();
  assert.equal(await page.save({ choice }), false);
  assert.equal(page.state.issue, 'save');
  assert.equal(page.state.choice, null);
  assert.equal(writes, 1);
  assert.equal(await page.retry(), true);
  assert.equal(writes, 2);
  assert.equal(page.state.issue, null);
  assert.deepEqual(page.state.choice, choice);
});

test('a lost save reply reconciles the committed value without resubmitting', async () => {
  const current = snapshot();
  let writes = 0;
  const page = workspace(async message => {
    if (message.action === 'snapshot') return structuredClone(current);
    current.record.draft = message.draft;
    current.generation++;
    writes++;
    throw Error('runtime_timeout');
  });
  await page.load();
  assert.equal(await page.save({ choice }), true);
  assert.equal(page.state.issue, null);
  assert.deepEqual(page.state.choice, choice);
  assert.equal(writes, 1);
});

test('a scoped navigation hint is consumed once and cannot express a commercial request', async () => {
  const current = snapshot();
  current.full_review_intent = fullReviewIntent(current.record.journey_id, current.record.draft_scope);
  const saves = [];
  const page = workspace(async message => {
    if (message.action === 'save_draft') {
      saves.push(message);
      current.record.draft = message.draft;
      current.generation++;
    }
    return structuredClone(current);
  });
  await page.load();
  assert.deepEqual(page.state.choice, choice);
  assert.equal(Object.hasOwn(saves[0], 'requested'), false);
  await page.save({ choice: null, requested: false });
  await page.load();
  assert.equal(page.state.choice, null);
  assert.equal(saves.length, 2);
});

test('a malformed owner snapshot stays unavailable until a confirmed retry', async () => {
  let reads = 0;
  const page = workspace(async () => ++reads === 1 ? { ...snapshot(), generation: 0 } : snapshot());
  await page.load();
  assert.equal(page.state.phase, 'unavailable');
  assert.equal(await page.save({ choice }), false);
  await page.load();
  assert.equal(page.state.phase, 'ready');
  assert.equal(reads, 2);
});
