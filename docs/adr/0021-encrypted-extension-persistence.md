# ADR 0021: Encrypt Full-mode extension persistence with a Brain-sealed key

- Status: accepted
- Date: 2026-08-30

Session amendment: [ADR 0024](0024-authenticated-companion-sessions.md) requires fresh authenticated Noise admission and identity proof before each worker unlock. Agent retains bootstrap envelopes and tickets only in memory; reconstruction uses the persisted pin and derives the same account storage key through a new encrypted session. HTTP bootstrap and key-release references below are superseded by the [session transport contract](../companion-session-transport.md).

Recovery amendment (2026-09-19): installation-global `companion_recovery_v1`
contains only the reconnect attempt count, next-attempt timestamp and schema.
It is stored before a handshake so worker reconstruction cannot bypass backoff;
it contains no account identity, key, ticket or signing material. Automatic
platform-refresh reservations remain inside the encrypted account partition's
credentials store and survive session loss and worker/browser restart. Existing
local-data deletion clears both records.

Extension amendment (2026-12-26): the exact configured extension origin below is
the origin of the extension recorded with the pairing, one of the two that
[ADR 0050](0050-desktop-onboarding-and-browser-tasks.md) accepts. The storage
key stays derived from that extension's identity.

Storage amendment (2026-12-27). Version 7 keeps the encrypted database name.
Before opening a partition, Agent checks for previous development formats.
An incompatible database blocks startup and stays untouched. A clean browser
profile can start independently. The existing explicit reset deletes extension
data, including any unsent events. There is no automatic conversion or reset.

## Decision

Encrypt every account-scoped IndexedDB value written by Full mode with
AES-256-GCM. Derive independent encryption, comparison and deterministic-index keys with
HKDF-SHA256 from a stable per-account root supplied by the local Brain. Use a
fresh 96-bit nonce for every write, authenticate the database/store/routing
envelope as additional data, and use HMAC-SHA256 tokens instead of plaintext
personal identifiers for private primary keys and indexes. History-job
primary keys use a two-level HMAC route (generation then exact job ID), which
keeps one hidden generation contiguous for bounded cursor scans without
revealing the generation or conversation identifier. Non-sensitive monotonic
sequence fields may remain clear where IndexedDB ordering requires them.

Brain derives the account root from the DPAPI CurrentUser-protected installation
master established by ADR 0019. The extension never persists that root. It
persists one opaque DPAPI-protected bootstrap containing the active account's
purpose-bound Agent credential. On worker or browser restart, only the exact
configured extension origin may present that bootstrap to the loopback Brain
and receive the account root and credential in a `no-store` response. After a
successful Agent handshake, rotation requires both matching config and
reconnect tickets before Brain reseals the bootstrap with the reconnect ticket.

The opaque bootstrap is the only addition to installation-global durable
extension state beyond `agent_installation_id`. It reveals neither account
identity nor credential without the same Windows user/device protection
boundary. The session partition pointer remains an account hash and never a raw
account identifier.

Full mode refuses to open an account partition when the Brain cannot unseal its
bootstrap, the key check does not match, a ciphertext or routing envelope fails
authentication, Web Crypto is unavailable or the profile is incompatible.
There is no plaintext fallback.

The encrypted outbox references a separate encrypted body by source sequence.
Only that body stores pending text. The authenticated reference carries the
original deadline. The body exposes its sequence and expiry for cleanup.
A browser alarm and worker startup can therefore remove expired bodies across
accounts without the desktop key. Each bounded transaction records only the
sequence and deadline of a removed body until Agent resolves the delivery.
If the clock moves back, Agent can distinguish this completed removal from
an unexpected missing body by comparing the marker with its reference.
The delivery path checks the deadline again before sending.

For each message ID, Agent
compares immutable fields, exact text and the normalized event kind using
separate HMAC-SHA256 tags under the database-bound comparison key. The input
binds the ID and the field being compared. Neither arbitrary kind data nor
the original text belongs in the receipt. The encrypted receipt also carries
the parent, sequence, origin, bounded observation facts and recovery state.
A tombstone needs only identities, provenance and the deletion flag.

Preview mode remains outside this boundary. Its seven-day metrics and consent
state use `chrome.storage.local` and contain no message content or account
authentication material. [ADR 0026](0026-preview-keyed-deduplication.md) replaces
the additive counts-only aggregate with a bounded local keyed deduplication index.

## Why

- IndexedDB and `chrome.storage.local` do not themselves establish the same
  explicit device-bound protection as Brain's DPAPI-backed persistence.
- A persisted non-extractable Web Crypto key prevents script export but does
  not specify how the browser protects the underlying key bytes on disk.
- Hiding only record bodies would still expose conversation, message, account,
  and credential lookup identifiers through object-store keys and indexes.
- A Brain-sealed bootstrap resolves MV3 worker restart without persisting a raw
  encryption key or requiring a user password.
- Refusing incompatible test data avoids silently abandoning an earlier
  database or deleting messages that are still waiting for delivery.

## Consequences

- Full mode requires the local Brain to be reachable whenever a fresh service
  worker process must unlock its account partition.
- Copied extension storage cannot be opened by a different Windows user/device.
  There is no portable extension-data export.
- Account-scoped database names, encrypted lookup tokens, store names, record
  counts, ciphertext sizes, expiry times and sequence ordering remain observable at
  rest; content and private identifiers do not.
- Encryption does not protect data from an authorized running extension, the
  local Brain after unlock, or compromise of the unlocked Windows user session.
- Re-pairing the same account re-derives the same partition root. Switching
  accounts replaces only the active sealed bootstrap; each account keeps an
  independently keyed database until local-data deletion.
- Packaging audits must verify that the Store background contains the encrypted
  adapter, sealed-bootstrap endpoints, and no plaintext credential record.

## Related

- [ADR 0008: Separate hosted provisioning from local runtime authentication](0008-production-authentication.md)
- [ADR 0010: Use bounded account-scoped history acquisition](0010-signer-history-acquisition-and-bounded-state.md)
- [ADR 0019: Encrypt local Brain persistence with device-bound keys](0019-encrypted-local-persistence.md)
- `legal/internal/decisions/SEC-001-extension-at-rest-protection.md`
