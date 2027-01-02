import assert from 'node:assert/strict';
import test from 'node:test';
import { beginValidation, initialReview, setupTask, validationResult } from '../ui/setup-state.mts';
import { payload } from '../test-fixtures/browser-task.mjs';

const flow = { stage: 'pre_mode', transaction_id: 'transaction-a', terms_event_id: 'terms', risk_event_id: 'risk' };
const model = {
  status: { consent: { mode: 'off' }, phase: 'off' },
  legal: { configured: true, requires_reauthorization: false, flow },
  pairing: { state: 'unpaired' }, config: {},
};
const workspace = { phase: 'ready', snapshot: { browser_task: null }, choice: { mode: 'preview', stage: 'review' } };

test('only two recorded acknowledgments can start a check, exactly once until explicit retry', () => {
  for (const omitted of ['terms_event_id', 'risk_event_id']) {
    assert.equal(beginValidation(null, { ...flow, [omitted]: null }), null);
  }
  const pending = beginValidation(null, flow);
  assert.equal(pending.phase, 'pending');
  assert.equal(beginValidation(pending, flow), null);
  assert.equal(beginValidation(pending, flow, true), null);

  const rejected = validationResult(pending, flow);
  assert.equal(rejected.phase, 'failed');
  assert.equal(beginValidation(rejected, flow), null);
  const retry = beginValidation(rejected, flow, true);
  assert.deepEqual(retry, pending);
  const accepted = { ...flow, stage: 'mode_selection' };
  const complete = validationResult(retry, accepted);
  assert.equal(complete.phase, 'complete');
  assert.equal(beginValidation(complete, accepted, true), null);
  assert.equal(beginValidation(complete, flow), null);

  const next = { ...flow, transaction_id: 'transaction-b' };
  assert.equal(validationResult(pending, { ...next, stage: 'mode_selection' }).phase, 'failed');
  assert.equal(beginValidation(rejected, next).transactionId, 'transaction-b');
});

test('projecting a review is repeatable and leaves the legal flow, workspace and choices untouched', () => {
  const review = { ...initialReview(), validation: validationResult(beginValidation(null, flow), flow) };
  const before = structuredClone({ model, workspace, review });
  const first = setupTask(model, workspace, review);
  assert.equal(first.view, 'consent');
  assert.equal(first.validationFailed, true);
  assert.deepEqual(setupTask(model, workspace, review), first);
  assert.deepEqual({ model, workspace, review }, before);
});

test('new setup starts with a choice and validated setup reopens its existing review', () => {
  const entry = { ...workspace, choice: null };
  const fresh = { ...model, legal: { ...model.legal, flow: { ...flow, terms_event_id: null, risk_event_id: null } } };
  assert.equal(setupTask(fresh, entry, initialReview()).view, 'start');
  const validated = { ...model, legal: { ...model.legal, flow: { ...flow, stage: 'mode_selection' } } };
  assert.equal(setupTask(validated, entry, initialReview()).view, 'consent');
  assert.equal(setupTask(validated, entry, initialReview()).reviewMode, 'preview');
});

test('active Full that needs site access offers the permission step before a desktop handoff', () => {
  const active = { ...model, status: { consent: { mode: 'full' }, phase: 'permission_required' } };
  const task = setupTask(active, { ...workspace, choice: null }, initialReview());
  assert.equal(task.view, 'access');
  assert.equal(task.requirement, 'site-access');
  assert.equal(task.journey.primaryAction, 'restore_access');
  assert.equal(task.journey.body, 'Full analytics needs access to read new messages.');
});

test('Full review requires an admitted task even when the scoped choice names Full', () => {
  const review = initialReview();
  const full = { ...workspace, choice: { mode: 'full', stage: 'review' } };
  const task = setupTask(model, full, review);
  assert.equal(task.view, 'desktop');
  const admitted = setupTask(model, { ...full, snapshot: { browser_task: payload() } }, review);
  assert.equal(admitted.view, 'consent');
  assert.equal(admitted.reviewMode, 'full');
  assert.equal(admitted.validationFailed, false);
  assert.equal(setupTask(model, full, review).view, 'desktop');
});

test('the first setup is ready only while the account is known, and a pause keeps its own state', () => {
  const entry = { ...workspace, choice: null, snapshot: { browser_task: payload() } };
  const accepted = { ...model, legal: { ...model.legal, flow: { ...flow, stage: 'mode_selection' } }, connectionRecovery: 'idle' };
  const shown = (consent, phase, account) => {
    const task = setupTask({ ...accepted, status: { consent, phase, observer: { account } } }, entry, initialReview());
    return [task.browserAccessReady, task.requirement, task.journey.title, task.journey.primaryLabel];
  };
  for (const phase of ['identity', 'full', 'transitioning', 'unavailable']) {
    assert.deepEqual(shown({ mode: 'full' }, phase, 'known').slice(0, 2), [true, 'browser-access-ready'], phase);
    for (const [account, title, label] of [
      ['missing', 'The app doesn’t see your OnlyFans account', 'Open the OnlyFans tab'],
      ['silent', 'The extension can’t read the OnlyFans tab', 'Open the OnlyFans tab'],
      ['unread', 'The extension can’t read your open OnlyFans tab', 'Open a new OnlyFans tab'],
      ['waiting', 'Opening OnlyFans…', null],
    ]) assert.deepEqual(shown({ mode: 'full' }, phase, account), [false, 'creator-account', title, label], phase);
  }
  for (const account of ['known', 'missing', 'silent', 'unread', 'waiting']) {
    assert.deepEqual(shown({ mode: 'paused', resume_mode: 'full' }, 'paused', account),
      [false, 'paused', 'Full analytics is paused', 'Resume'], account);
  }
});

test('revocation cannot restore a Full review from the previous draft without a browser task', () => {
  const revoked = { ...model, status: { consent: { mode: 'revoked' }, phase: 'revoked' } };
  const full = { ...workspace, choice: { mode: 'full', stage: 'review' } };
  assert.equal(setupTask(revoked, full, initialReview()).view, 'start');
  assert.equal(setupTask(revoked, full, { ...initialReview(), revokedChoice: true }).view, 'desktop');
  const admitted = setupTask(revoked, { ...full, snapshot: { browser_task: payload() } }, initialReview());
  assert.equal(admitted.view, 'consent');
  assert.equal(admitted.reviewMode, 'full');
});
