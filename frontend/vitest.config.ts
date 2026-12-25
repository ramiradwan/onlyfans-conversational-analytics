import { defineConfig } from 'vitest/config';

import { aliasEntries } from './scripts/aliases.config.js';

// The workers inherit the zone. Without it, every day in a test depends on the computer.
process.env.TZ = 'UTC';

export default defineConfig({
  resolve: {
    alias: aliasEntries,
  },
  test: {
    environment: 'jsdom',
    include: ['tests/**/*.test.{js,ts,tsx}'],
    setupFiles: ['tests/setup.ts'],
    // Headroom above the 5s default for jsdom environment setup under parallel load.
    testTimeout: 15000,
  },
});
