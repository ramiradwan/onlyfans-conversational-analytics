// The same bounded metadata travels on live changes and snapshot records.
// Only the passive subset may cross the page boundary.
const FIELDS = ['v', 'sources', 'basis', 'media_count', 'is_from_queue', 'changed_at', 'reply'];
const SOURCES = ['authenticated-history', 'passive-history', 'passive-message'];
const BASES = ['unknown', 'page', 'participant', 'flag', 'explicit'];
const STATES = ['unavailable', 'absent', 'null', 'unsupported', 'conflict'];
const REPLY_STATES = ['unavailable', 'absent', 'null', 'no-id', 'null-id', 'unsupported', 'conflict'];

function isTimestamp(value) {
  return typeof value === 'string' && value.length === 24 && !value.startsWith('0000')
    && Number.isFinite(Date.parse(value)) && new Date(value).toISOString() === value;
}

function isReference(reply, messageId) {
  if (!Array.isArray(reply)) return false;
  if (reply.length === 1) return REPLY_STATES.includes(reply[0]);
  return reply.length === 2 && reply[0] === 'ref'
    && typeof reply[1] === 'string' && /^[A-Za-z0-9_-]{1,200}$/.test(reply[1])
    && reply[1] !== messageId;
}

export function isMessageObservation(value, messageId) {
  if (!value || typeof value !== 'object' || Array.isArray(value)
    || Object.keys(value).length !== FIELDS.length || !FIELDS.every((key) => Object.hasOwn(value, key))
    || value.v !== 1 || !BASES.includes(value.basis)) return false;
  const { sources, media_count: count, is_from_queue: queued, changed_at: changed } = value;
  if (!Array.isArray(sources) || !sources.length || sources.length > SOURCES.length) return false;
  for (let i = 0; i < sources.length; i++) {
    if (!SOURCES.includes(sources[i]) || (i > 0 && sources[i - 1] >= sources[i])) return false;
  }
  return (STATES.includes(count) || (Number.isInteger(count) && count >= 0 && count <= 2147483647))
    && (STATES.includes(queued) || typeof queued === 'boolean')
    && (STATES.includes(changed) || isTimestamp(changed))
    && isReference(value.reply, messageId);
}

export function isPassiveObservation(value, messageId) {
  return isMessageObservation(value, messageId)
    && value.sources.length === 1 && value.sources[0] !== 'authenticated-history';
}

// Each delta describes a single acquisition. Only snapshots combine sources.
export function validDeltaSource({ change, acquisition_origin: origin }) {
  const observation = change.type === 'message.upsert' && change.message.observation;
  return !observation || (observation.sources.length === 1
    && (observation.sources[0] === 'authenticated-history') === (origin === 'signer'));
}

// Neither acquisition order nor a later timestamp can select a winner.
// Conflicts persist until the source record itself is removed.
function reconcile(left, right, states) {
  if (left === right) return left;
  if (left === 'conflict' || right === 'conflict') return 'conflict';
  const a = states.indexOf(left);
  const b = states.indexOf(right);
  if (a < 0 && b < 0) return 'conflict';
  if (a < 0 || (b >= 0 && a > b)) return left;
  return right;
}

function mergeReply(left, right) {
  // Target identifiers are opaque and can themselves be words like "null".
  if (left[0] === 'conflict' || right[0] === 'conflict') return ['conflict'];
  if (left[0] === 'ref' && right[0] === 'ref') return left[1] === right[1] ? left : ['conflict'];
  if (left[0] === 'ref') return left;
  if (right[0] === 'ref') return right;
  return [reconcile(left[0], right[0], REPLY_STATES)];
}

export function mergeObservation(left, right) {
  if (!left || !right) return left ?? right;
  return {
    v: 1,
    sources: [...new Set([...left.sources, ...right.sources])].sort(),
    basis: BASES[Math.max(BASES.indexOf(left.basis), BASES.indexOf(right.basis))],
    media_count: reconcile(left.media_count, right.media_count, STATES),
    is_from_queue: reconcile(left.is_from_queue, right.is_from_queue, STATES),
    changed_at: reconcile(left.changed_at, right.changed_at, STATES),
    reply: mergeReply(left.reply, right.reply),
  };
}
