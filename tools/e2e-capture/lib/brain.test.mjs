import assert from 'node:assert/strict';
import path from 'node:path';
import { test } from 'node:test';

import { BrainProcess, SHORT_AGENT_LEASE } from './brain.mjs';

test('each Brain start selects the analytics store beside its own auth store', () => {
  for (const [directory, textAnalysisFixture] of [['first', null], ['second', null], ['text', 'joint']]) {
    const brain = new BrainProcess({
      authDatabasePath: path.resolve(directory, 'auth.sqlite3'),
      textAnalysisFixture,
    });
    const expected = path.resolve(directory, 'analytics-projections.sqlite3');
    assert.equal(brain.processEnvironment().ANALYTICS_PROJECTION_DATABASE_PATH, expected);
  }
});

test('the program keeps its own heartbeat and lease unless a test shortens them', () => {
  const authDatabasePath = path.resolve('first', 'auth.sqlite3');
  const unchanged = new BrainProcess({ authDatabasePath }).processEnvironment();
  const shortened = new BrainProcess({ authDatabasePath, environmentOverrides: SHORT_AGENT_LEASE }).processEnvironment();
  for (const [name, value] of Object.entries(SHORT_AGENT_LEASE)) {
    assert.equal(unchanged[name], process.env[name], name);
    assert.equal(shortened[name], value, name);
  }
});
