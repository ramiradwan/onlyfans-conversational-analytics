import assert from 'node:assert/strict';
import path from 'node:path';
import { test } from 'node:test';

import { BrainProcess } from './brain.mjs';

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
