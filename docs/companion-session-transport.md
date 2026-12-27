<!-- CODE-VERIFY: app/api/endpoints/companion_session.py app/transport/manager.py extension/runtime/browser-surface.mts app/security/companion_session_authority.py app/security/analysis_authorization.py app/transport/companion_records.py app/transport/companion_channel.py extension/transport/companion-channel.mts extension/transport/companion-fragments.mts extension/runtime/companion-client.mts -->

# Companion session transport

Full-mode communication uses `Noise_KK_25519_ChaChaPoly_SHA256` on `ws://127.0.0.1:17871/ws/agent`. [ADR 0024](adr/0024-authenticated-companion-sessions.md) defines the trust boundary; the [pairing contract](companion-pairing-contract.md) defines the pinned identities and fixed prologue. Preview opens no companion connection.

## Admission

The first binary message contains the raw 32-byte pairing ID followed by the initiator's first Noise handshake message. The selector is public. No credential is sent in a URL, opening header, subprotocol, or handshake payload.

Brain sends the responder handshake. Agent sends the encrypted bytes `00 || UTF8("client-ready")`; Brain replies with `00 || UTF8("server-ready")`. Brain then sends one encrypted `01 || UTF8(JSON)` record containing `session.authorization` and its two exact compact grants. Agent verifies that authorization against its pins before sending any Full-mode record.

Brain admits the complete handshake within two seconds. The authorization ciphertext is at most 36,864 bytes. Routine ciphertexts are at most 4,096 bytes. Sessions expire within 900 seconds, at the applicable grant boundary, or after 1,048,576 records, whichever occurs first. Reconnects use new handshakes and fresh challenges. Invalid framing, authentication, replay, clock rollback, authorization loss or cancellation closes the session with a fixed error.

## Routine documents

Each encrypted record contains `01 || UTF8(JSON fragment)`. A fragment has exactly these fields:

```json
{"type":"fragment","id":"canonical-uuid","index":0,"final":true,"data":"base64url"}
```

`data` is canonical unpadded base64url encoding of at most 2,800 raw bytes. Every nonfinal chunk has exactly 2,800 bytes. Indexes start at zero and increase contiguously under one UUID; interleaved documents are refused. One direction assembles at most one document, up to 524,288 UTF-8 bytes, within ten seconds. Duplicate JSON keys, nonfinite values and malformed UTF-8 are refused. A complete outgoing document also has a ten-second deadline. Incoming and outgoing application queues and concurrent RPCs are bounded.

The reconstructed document is either an existing protocol v2 envelope or an RPC. Protocol schemas, canonical-ingestion ownership, fencing tokens and acknowledgement rules remain unchanged.

```json
{"type":"rpc.request","id":"canonical-uuid","method":"agent.challenge","params":{}}
```

Responses contain exactly `type`, the same `id`, and either `result` or a fixed payload-free `error`. Repeated RPC IDs and more than 1,024 requests in one session are refused.

Hello fields remain closed. New features negotiate only through capabilities and RPCs. Agent hello accepts at most 32 capability tokens, each at most 64 characters matching `[a-z][a-z0-9]*(\.[a-z][a-z0-9]*)+`. Unknown tokens are dropped before negotiation and never echoed in responses, logs or diagnostics. Malformed tokens or no known capability reject the hello, and duplicate handling is unchanged. An unserved string RPC method returns `{"type":"rpc.response","id":<id>,"error":"unknown_method"}` without closing the channel. Its ID still counts toward replay protection and the 1,024-request limit. Exact keys, canonical UUID IDs, non-string methods, known-method failures and the ten-second timeout retain their existing refusal and close behavior.

## Encrypted operations

| Method | Purpose |
| --- | --- |
| `agent.challenge` | Issue a fresh session-bound challenge with a 30-second deadline. |
| `agent.authenticate` | Verify the pinned Agent P-256 identity proof; issue an Agent ticket and opaque storage bootstrap. |
| `agent.analysis.readiness` | After Agent authentication, return only closed nonsecret commercial-authority and licensed-analysis-admission states derived from current durable authority. |
| `agent.config.get` | Authenticate the current Agent configuration ticket; return the immutable configuration or an ETag match. |
| `agent.storage.unseal` | Validate the account-bound bootstrap and return the stable account storage key with this session's fresh ticket. |
| `agent.storage.rotate` | Validate this session's reconnect and configuration credentials and reseal its bootstrap. |
| `agent.browser-task.capabilities` | After Agent authentication, record the closed controls and task purposes this session accepts: exactly `controls` `["browser.task.end"]` and a sorted, known `task_purposes` list. Returns `{}`. |
| `agent.browser-task.waiting` | After this session's `agent.browser-task.capabilities`, record that it accepts the closed waiting-window controls. Params are exactly `{}`. Returns `{}`. |
| `agent.surface.report` | After Agent authentication, record the extension's closed browser state (`schema` `ofca-browser-surface/v1`, `capture`, `site_access`, `history_permission`, `legal_review_required`) for `agent.state`, and admit the session for controls. Returns `{}`. |

## Scoped capture status

The optional authenticated agent.capture-control.status RPC admits the existing browser surface and scope atomically with exactly {surface,status}, or updates an existing report with {status}. It returns {}. Status is null if unavailable, otherwise exactly {owner_scope,consent_epoch,policy_revision,capture,receipt}. Owner scope is a SHA-256 digest of the authenticated account and pairing; consent epoch is a UUID4; capture is active or paused. Receipt is null or exactly {operation_id,action,previous_consent_epoch,outcome}. Action is pause or resume and outcome is applied or refused. Applied requires a distinct current saved epoch and matching resulting mode; refused retains the previous epoch. The extension retains the candidate locally and the runtime holds only the current authenticated session report. A scoped session accepts no legacy capture command.

## Session controls

Brain sends a control as a routine document with exactly `type` `session.control`, a canonical UUID `id`, and an `action` of `capture.pause`, `capture.resume`, or `companion.revoked` ([ADR 0045](adr/0045-desktop-led-extension-setup.md)). Agent refuses any other shape by closing the session, ignores a repeated `id`, and applies pause and resume through its consent controller. Brain sends controls only to sessions that have reported browser state, and `companion.revoked` only to sessions of the pin being revoked.

For scoped capture, Brain sends a session.control document with action capture.control and payload exactly {operation_id,action,owner_scope,consent_epoch,policy_revision}. Brain admits one unambiguous current pairing with the requested scope; Agent rechecks its scope before committing. The receipt establishes the consent transition, not socket delivery or successful ingestion. No unresolved desktop request is persisted or automatically replayed.

Agent calls `agent.browser-task.capabilities` once per session, after its first browser state report. A session that called it also receives `browser.task.end` with only `task_id` and `admission_generation` when a task Brain dispatched to its pairing ends. The control is a notification and carries no outcome. Agent matches it to an active task or ignores it. Brain sends it to no other session, so an older extension never receives it.

After a successful capabilities call, Agent calls `agent.browser-task.waiting`. An older Brain answers it as an unknown method and the session continues without the waiting controls. When Brain accepts a sign-in selection for an extension-flow account, it sends a session that called it `browser.task.waiting` with only `operation_id` and an integer `expires_at` at most 60 seconds ahead. The extension opens its sign-in popup on a local waiting page and later shows that operation's dispatched ceremony in the same window. Unless the operation's browser task was dispatched to the extension, Brain then sends `browser.task.waiting.end` with only `operation_id`, and the extension removes a window that is still waiting. Neither control carries a ceremony, a URL or an outcome, and Brain sends them to no other session.

While consent is paused from Full, Agent keeps a control-only session. It runs `agent.challenge`, `agent.authenticate`, and `agent.surface.report`, and never `agent.storage.unseal` or `agent.hello`.

`agent.analysis.readiness` returns exactly `schema`, `commercial_authority`, and `analysis_admission`. It does not return CapabilityLicense bytes, license/issuance/seat/reference identifiers, grants, packages, tickets, or signing material, and evaluating readiness admits no analysis. Each new analysis evaluates the same stored authority for itself.

After authentication and storage unlock, Agent sends the unchanged protocol v2 `agent.hello` inside the encrypted stream. Tickets cannot authorize another session or a plaintext route. The configuration credential becomes reusable only within the handle that consumed it, with authorization rechecked on every use. Agent retains session credentials and unlocked keys in memory; durable Full data remains encrypted.

The identity proof uses canonical base64url low-S ES256 P1363. Its signing input is `UTF8("OFCA-AGENT-REQUEST-V1") || 00`, followed by uint32 big-endian byte-length-prefixed UTF-8 fields, in order: session ID, challenge, `POST`, `/agent/session-ticket`, lowercase SHA-256 hexadecimal digest of the empty body, `agent-websocket`, Agent installation ID, creator account ID, base64url pairing ID, and Brain installation ID. The method and path are purpose bindings, not HTTP endpoints. `request_signing_message()` in `app/security/companion_session_authority.py` owns this encoding.

## Lifecycle

Every canonical write rechecks the session's authority while holding an authentication transaction through the synchronous data commit. Revocation serializes against that check. Brain also polls idle session authority every 250 milliseconds. Grant refresh changes the references selected for the next session; references already frozen into a running session cannot be silently substituted.

Bridge can revoke an account-scoped pin from Settings; Brain first sends `companion.revoked`, and Agent forgets its pin if Brain then closes the session within three seconds. Agent can forget its companion from Options while Bridge cannot reach it. Pairing comparison opens in a persistent extension window so switching focus to Bridge does not cancel the attempt; closing that window cancels it. Forgetting or account/consent changes abort pending work, close active sessions and prevent late results from restoring authority. A cancelled or expired pairing cannot admit a later signer or storage completion. Highest admitted pairing generations survive forgetting.

Production HTTP routes do not release Agent tickets, configuration or storage keys. The Agent socket origin serves no Bridge HTTP content and issues no cookies. The extension CSP permits the exact loopback WebSocket origin. The manifest requires host access to `http://bridge.localhost/*` and grants none for `127.0.0.1`. The public provisioning-identity external message is available only before pairing and carries no Full-mode credential.
