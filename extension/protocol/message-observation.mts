// The same bounded metadata travels on live changes and snapshot records.
// Only the passive subset may cross the page boundary.
const FIELDS = ['v', 'sources', 'basis', 'media_count', 'is_from_queue', 'changed_at', 'reply'];
const SOURCES = ['authenticated-history', 'passive-history', 'passive-message'] as const;
const BASES = ['unknown', 'page', 'participant', 'flag', 'explicit'] as const;
const STATES = ['unavailable', 'absent', 'null', 'unsupported', 'conflict'] as const;
const REPLY_STATES = ['unavailable', 'absent', 'null', 'no-id', 'null-id', 'unsupported', 'conflict'] as const;

export type ObservationState = typeof STATES[number];
type Reply = ['ref', string] | [typeof REPLY_STATES[number]];
export interface MessageObservation {
  v: 1;
  sources: typeof SOURCES[number][];
  basis: typeof BASES[number];
  media_count: number | ObservationState;
  is_from_queue: boolean | ObservationState;
  changed_at: string;
  reply: Reply;
}

function member<T extends string>(list: readonly T[], value: unknown): value is T {
  return list.some(item => item === value);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isTimestamp(value: unknown) {
  return typeof value === 'string' && value.length === 24 && !value.startsWith('0000')
    && Number.isFinite(Date.parse(value)) && new Date(value).toISOString() === value;
}

function isReference(reply: unknown, messageId: string): reply is Reply {
  if (!Array.isArray(reply)) return false;
  if (reply.length === 1) return member(REPLY_STATES, reply[0]);
  return reply.length === 2 && reply[0] === 'ref'
    && typeof reply[1] === 'string' && /^[A-Za-z0-9_-]{1,200}$/.test(reply[1])
    && reply[1] !== messageId;
}

export function isMessageObservation(value: unknown, messageId: string): value is MessageObservation {
  if (!isRecord(value)
    || Object.keys(value).length !== FIELDS.length || !FIELDS.every((key) => Object.hasOwn(value, key))
    || value.v !== 1 || !member(BASES, value.basis)) return false;
  const { sources, media_count: count, is_from_queue: queued, changed_at: changed } = value;
  if (!Array.isArray(sources) || !sources.length || sources.length > SOURCES.length) return false;
  let previous = '';
  for (const source of sources) {
    if (!member(SOURCES, source) || previous >= source) return false;
    previous = source;
  }
  return (member(STATES, count) || (typeof count === 'number' && Number.isInteger(count) && count >= 0 && count <= 2147483647))
    && (member(STATES, queued) || typeof queued === 'boolean')
    && (member(STATES, changed) || isTimestamp(changed))
    && isReference(value.reply, messageId);
}

export function isPassiveObservation(value: unknown, messageId: string): value is MessageObservation {
  return isMessageObservation(value, messageId)
    && value.sources.length === 1 && value.sources[0] !== 'authenticated-history';
}

// Each delta describes a single acquisition. Only snapshots combine sources.
export function validDeltaSource({ change, acquisition_origin: origin }: {
  change: { type: string; message?: { observation?: MessageObservation } };
  acquisition_origin: 'signer' | 'passive';
}) {
  const observation = change.type === 'message.upsert' && change.message?.observation;
  return !observation || (observation.sources.length === 1
    && (observation.sources[0] === 'authenticated-history') === (origin === 'signer'));
}

// Neither acquisition order nor a later timestamp can select a winner.
// Conflicts persist until the source record itself is removed.
function reconcile<T>(left: T, right: T, states: readonly unknown[]): T | 'conflict' {
  if (left === right) return left;
  if (left === 'conflict' || right === 'conflict') return 'conflict';
  const a = states.indexOf(left);
  const b = states.indexOf(right);
  if (a < 0 && b < 0) return 'conflict';
  if (a < 0 || (b >= 0 && a > b)) return left;
  return right;
}

function mergeReply(left: Reply, right: Reply): Reply {
  // Target identifiers are opaque and can themselves be words like "null".
  if (left[0] === 'conflict' || right[0] === 'conflict') return ['conflict'];
  if (left[0] === 'ref' && right[0] === 'ref') return left[1] === right[1] ? left : ['conflict'];
  if (left[0] === 'ref') return left;
  if (right[0] === 'ref') return right;
  return [reconcile(left[0], right[0], REPLY_STATES)];
}

export function mergeObservation(
  left: MessageObservation | undefined, right: MessageObservation | undefined,
): MessageObservation | undefined {
  if (!left || !right) return left ?? right;
  return {
    v: 1,
    sources: [...new Set([...left.sources, ...right.sources])].sort(),
    basis: BASES.indexOf(left.basis) >= BASES.indexOf(right.basis) ? left.basis : right.basis,
    media_count: reconcile(left.media_count, right.media_count, STATES),
    is_from_queue: reconcile(left.is_from_queue, right.is_from_queue, STATES),
    changed_at: reconcile(left.changed_at, right.changed_at, STATES),
    reply: mergeReply(left.reply, right.reply),
  };
}
