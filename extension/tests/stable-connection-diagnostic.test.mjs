import test from 'node:test';
import assert from 'node:assert/strict';
import { stripVTControlCharacters } from 'node:util';
import { expect } from '@playwright/test';
import playwrightUtil from '../node_modules/playwright/lib/util.js';
import playwrightExpect from '../node_modules/playwright/lib/matchers/expect.js';
import { base as reporter } from 'playwright/lib/runner';
import { buildStableConnectionDiagnostic, redactStableConnectionAssertionError, verifyStableConnection, withoutReportedExpectStep } from '../../tools/e2e-capture/lib/stable-connection-diagnostic.mjs';

const { serializeError } = playwrightUtil;

async function renderStableFailure(actual = null) {
  const initialConnection = 'synthetic_expected_token';
  const worker = { url: () => '/background.js' };
  const attachments = [];
  const output = [];
  const error = await verifyStableConnection({
    expect, playwrightExpect, initialConnection, worker,
    readSummary: async () => ({ connectionToken: actual, lastHeartbeatAt: '2026-01-01T00:00:00Z', agentStatus: 'private_status' }),
    context: { serviceWorkers: () => [worker] },
    progress: () => ({ statusPolls: 2, lastStatusPollAt: 90, popupClosedAt: 95, workerStartsDuringStep: 0 }),
    extensionState: async () => ({
      connectionToken: initialConnection, workerInstanceId: 'private_worker',
      runtimeReady: true, socketOpen: false, sessionBound: false,
      connectionEvents: Array.from({ length: 24 }, (_, at) => ({
        at, event: 'channel-close', code: 4001, reason: 'private_reason', wasStable: true,
      })),
    }),
    attach: async (name, options) => {
      attachments.push({ name, ...options, body: Buffer.from(options.body) });
    },
    log: line => output.push(line),
  }).catch(failure => failure);
  assert.equal(error?.matcherResult?.name, 'toBe');
  const result = { status: 'failed', retry: 0, errors: [serializeError(error)], attachments, steps: [] };
  const testCase = {
    expectedStatus: 'passed', results: [result], tags: [],
    location: { file: new URL(import.meta.url).pathname, line: 1, column: 1 },
    titlePath: () => ['', '', '', 'stable connection'],
  };
  const formatted = reporter.formatFailure(reporter.nonTerminalScreen, { rootDir: '.', tags: [] }, testCase, 1);
  return { printed: [...output, formatted].join('\n'), output, attachments };
}

test('stable failure prints the complete safe report beyond the reporter attachment limit', async () => {
  const { printed, attachments } = await renderStableFailure();
  const report = attachments[0].body.toString();
  assert.ok(report.length > 300);
  assert.ok(printed.includes(report), 'The complete safe report must reach the job log');
  assert.equal(JSON.parse(report).extension.connectionEvents.length, 24);
});

test('stable failure printed text excludes tokens and unallowlisted fields', async () => {
  for (const actual of [null, 'synthetic_actual_token']) {
    const { printed, output } = await renderStableFailure(actual);
    assert.ok(output.length > 0, 'Exercise the diagnostic log output');
    assert.doesNotMatch(printed, /synthetic_(?:actual|expected)_token|private_/u);
    assert.match(printed, /\[redacted\]/u);
    assert.match(printed, /"connectionPresent":(?:true|false)/u);
    assert.match(printed, /"reason":"other"/u);
  }
});

test('stable token assertion creates no early runner step with raw values', () => {
  const actual = 'synthetic_step_actual_token';
  const expected = 'synthetic_step_expected_token';
  const originalConfig = playwrightExpect.expectConfig();
  const reportedSteps = [];
  const testInfo = {
    _addStep(data) {
      reportedSteps.push(JSON.stringify(data));
      return { complete(result) {
        if (result.error) reportedSteps.push(JSON.stringify(serializeError(result.error)));
      } };
    },
  };
  playwrightExpect.setExpectConfig({ ...originalConfig, testInfo });
  try {
    try { expect(actual).toBe(expected); } catch {}
    assert.ok(reportedSteps.join('').includes(expected));
    reportedSteps.length = 0;
    let failure;
    try { withoutReportedExpectStep(() => expect(actual).toBe(expected), playwrightExpect); }
    catch (error) { failure = error; }
    assert.ok(failure);
    assert.deepEqual(reportedSteps, []);
    const firstFrame = serializeError(failure).stack.split('\n').find((line) => line.trim().startsWith('at '));
    assert.match(firstFrame, /stable-connection-diagnostic\.test\.mjs:\d+:/u);
    assert.equal(playwrightExpect.expectConfig().testInfo, testInfo);
  } finally {
    playwrightExpect.setExpectConfig(originalConfig);
  }
});

test('stable connection assertion redacts every reported token field and retains its frame', () => {
  const actual = 'synthetic_actual_connection_token';
  const expected = 'synthetic_expected_connection_token';
  const originalExpectLine = () => expect(actual).toBe(expected);
  let failure;
  try { originalExpectLine(); }
  catch (error) { failure = error; }
  assert.ok(failure);
  const originalFrame = failure.stack.split('\n').find((line) => line.includes('originalExpectLine ('));
  assert.ok(originalFrame);
  failure.cause = new Error(`cause ${actual} ${expected}`);
  failure.matcherResult.ariaSnapshot = `${actual} ${expected}`;
  const serialize = (error) => {
    const result = serializeError(error);
    if (error.matcherResult?.ariaSnapshot !== undefined) result.errorContext = error.matcherResult.ariaSnapshot;
    return result;
  };
  const unredacted = JSON.stringify({ serialized: serialize(failure), matcherResult: failure.matcherResult });
  assert.ok(unredacted.includes(actual));
  assert.ok(unredacted.includes(expected));
  const redacted = redactStableConnectionAssertionError(failure, actual, expected);
  assert.equal(redacted, failure);
  const reported = JSON.stringify({ serialized: serialize(redacted), matcherResult: redacted.matcherResult });
  assert.equal(reported.includes(actual), false);
  assert.equal(reported.includes(expected), false);
  assert.equal(redacted.matcherResult.actual, undefined);
  assert.equal(redacted.matcherResult.expected, undefined);
  assert.ok(redacted.stack.includes(originalFrame));
  const firstReportedFrame = serialize(redacted).stack.split('\n').find((line) => line.trim().startsWith('at '));
  assert.equal(firstReportedFrame, originalFrame);
});

test('stable connection report contains only derived facts', () => {
  const report = buildStableConnectionDiagnostic({
    at: 100, statusPolls: 2, lastStatusPollAt: 90, popupClosedAt: 95,
    workerStartsDuringStep: 1, originalWorkerAlive: false,
    brain: { status: 'private_status', lastHeartbeatAt: 'private_time', connectionPresent: false },
    extension: {
      workerInstanceId: 'private_worker_id', appliedConfigRevision: 'private_revision',
      runtimeReady: true, socketOpen: false, sessionBound: false,
      lastHeartbeatSentAt: 80, reconnectTimerPresent: true, recoveryAttempts: 2,
      connectionEvents: [{ at: 85, event: 'channel-close', code: 1008, reason: 'private_note', wasStable: true },
        { at: 75, event: 'connect-start' }, { at: 90, event: 'facade-close' }],
      preview: 'private_preview',
    },
    stateError: new Error('private_error_text'),
  });
  assert.equal(report.workerChangedDuringStep, true);
  assert.equal(report.stateError, 'Error');
  assert.equal(report.extension.connectionEvents[0].reason, 'other');
  assert.deepEqual(report.extension.connectionEvents.map((entry) => entry.event), ['channel-close', 'connect-start', 'facade-close']);
  assert.equal(JSON.stringify(report).includes('private_'), false);
  assert.equal(Object.hasOwn(report.extension, 'workerInstanceId'), false);
});

test('stable token redaction covers colored overlapping values while retaining unrelated formatting', () => {
  const actual = 'synthetic_connection';
  const expected = `${actual}_expected`;
  const colored = value => `${value.slice(0, 10)}\u001b[7m${value.slice(10)}\u001b[27m`;
  const safe = '\u001b[32munchanged diagnostic\u001b[39m';
  const failure = new RangeError(`Expected: ${colored(expected)}\nReceived: ${colored(actual)}`);
  const originalFrame = '    at originalAssertion (synthetic.spec.mjs:12:3)';
  failure.stack = `RangeError: ${failure.message}\n${originalFrame}`;
  const cause = new TypeError(colored(actual));
  const nested = new Error(colored(expected));
  failure.cause = cause; failure.errors = [nested];
  failure.matcherResult = { actual, expected, message: failure.message,
    ariaSnapshot: colored(expected), unrelated: safe };

  const redacted = redactStableConnectionAssertionError(failure, actual, expected);
  assert.equal(redacted, failure);
  assert.equal(redacted.constructor, RangeError);
  assert.equal(redacted.cause, cause);
  assert.equal(redacted.errors[0], nested);
  const fields = [redacted.message, redacted.stack, cause.message, cause.stack,
    nested.message, nested.stack, redacted.matcherResult.message, redacted.matcherResult.ariaSnapshot];
  for (const field of fields) {
    assert.equal(stripVTControlCharacters(field).includes(actual), false);
    assert.equal(stripVTControlCharacters(field).includes(expected), false);
    assert.ok(field.includes('[redacted]'));
  }
  assert.equal(redacted.matcherResult.actual, undefined);
  assert.equal(redacted.matcherResult.expected, undefined);
  assert.equal(redacted.matcherResult.unrelated, safe);
  assert.ok(redacted.stack.endsWith(originalFrame));
  assert.equal(redacted.message, 'Expected: [redacted]\nReceived: [redacted]', 'longest token is redacted first');
});

test('stable step keeps the token equality assertion and attaches diagnostics', async () => {
  const initialConnection = 'synthetic_expected_token';
  const original = new Error('Original assertion failure');
  const attachments = [];
  const run = actual => verifyStableConnection({
    initialConnection, playwrightExpect,
    readSummary: async () => ({ connectionToken: actual }),
    expect(value) {
      assert.equal(value, actual);
      assert.equal(playwrightExpect.expectConfig().testInfo, null);
      return { toBe(expected) {
        assert.equal(expected, initialConnection);
        if (value !== expected) throw original;
      } };
    },
    worker: {}, context: { serviceWorkers: () => [] },
    progress: () => ({}), log() {},
    attach: async (name, options) => { attachments.push({ name, ...options }); },
  });
  await run(initialConnection);
  assert.equal(attachments.length, 0);
  await assert.rejects(run('synthetic_changed_token'), error => error === original);
  assert.equal(attachments.length, 1);
  assert.equal(attachments[0].name, 'stable-connection-diagnostic');
  assert.equal(attachments[0].contentType, 'application/json');
  assert.equal(JSON.parse(attachments[0].body).workerChangedDuringStep, true);
});
