import { z } from 'zod';

import { readBoundedFindingsJson } from './findingsClient';
import { publicationId } from './findingsPublication';
import { readStoreData } from '../services/startupReadiness';

const count = z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER);
const progressSchema = z.object({
  schema_version: z.literal('recurring-views-progress.v2'),
  account_ref: z.string().regex(/^a1:[a-f0-9]{64}$/),
  profile_sha256: z.string().regex(/^[a-f0-9]{64}$/),
  enrollment_id: z.string().min(1).max(128),
  source_revision: count,
  mode: z.enum(['enabled', 'paused']),
  scan_complete: z.boolean(),
  discovered: count,
  pending: count,
  running: count,
  assessed: count,
  partly_read: count.default(0),
  unreadable: count,
  current_publication_id: publicationId.nullable(),
}).strict();

export type RecurringProgress = z.infer<typeof progressSchema>;

export function parseRecurringProgress(value: unknown, accountRef: string, profile: string): RecurringProgress {
  const progress = progressSchema.parse(value);
  const total = [progress.pending, progress.running, progress.assessed, progress.partly_read, progress.unreadable]
    .reduce((sum, item) => sum + BigInt(item), 0n);
  if (progress.account_ref !== accountRef || progress.profile_sha256 !== profile ||
      total !== BigInt(progress.discovered) || (!progress.scan_complete && progress.current_publication_id !== null)) {
    throw new Error('Report progress could not be verified.');
  }
  return progress;
}

export type ProgressRead =
  | { kind: 'current'; value: RecurringProgress }
  | { kind: 'inactive' } | { kind: 'denied' } | { kind: 'error' };

export async function readRecurringProgress(accountRef: string, profile: string, signal: AbortSignal): Promise<ProgressRead> {
  const response = await readStoreData('analytics', fetch, '/api/v1/nlp/recurring-views/progress', {
    credentials: 'same-origin', cache: 'no-store', redirect: 'error',
    headers: { Accept: 'application/json' }, signal,
  });
  if (response.status === 401 || response.status === 403) return { kind: 'denied' };
  // The account has no enabled or paused enrollment for recurring mentions.
  if (response.status === 404) return { kind: 'inactive' };
  if (!response.ok) return { kind: 'error' };
  return { kind: 'current', value: parseRecurringProgress(await readBoundedFindingsJson(response), accountRef, profile) };
}
