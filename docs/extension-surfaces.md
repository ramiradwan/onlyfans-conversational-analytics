# Extension surfaces

Design reference: **Extension Surfaces Refactor.dc.html**, supplied for this refactor.
Initial implementation base: `a97b311a4ca351d85182a2af91649e414fa98da5`.
Integrated upstream recovery fix: `e70f634a1cbf4cbccae3e895978bea8e28572da2`.

## Surface ownership

| Surface | Responsibilities |
| --- | --- |
| `extension/setup.html` | Legal review, mode choice, browser access, pairing, status, Preview counts, pause, resume and continuation. |
| `extension/options.html` | Extension access, connection details, local data controls, and links to desktop settings. Forget appears only while Bridge cannot reach the extension. |
| Bridge | Starts extension setup and pairing through the desktop port, confirms pairing, owns desktop settings, and owns pause, resume, and disconnect while it can reach the extension. See [ADR 0045](adr/0045-desktop-led-extension-setup.md). |

Setup and Options are packaged extension pages. They do not import Bridge views,
stores, sessions, or API clients. Bridge reaches them only through the desktop
port, which can open them in a compact window (`setup.html#desktop`). They share the existing generated static tokens,
fonts, and extension presentation helpers. No permissions, external messaging
origins, or network policy are added to make the full pages work.

## State and commands

`extension/runtime/ui-surfaces.mts` admits only named top-level extension documents.
Setup owns legal acceptance and pairing requests. Options owns deletion, revocation,
and forgetting a connection. The workspace owns Preview pause and resume.
The worker reports Full control ownership as `desktop`, `offline` or `unknown`.
Only confirmed offline status enables local Full controls. The worker checks
ownership again when applying an action. Options follows the same rule for Forget.

Setup reads the current workspace, draft, desktop adoption and browser task
in one snapshot. A draft write must match the current scope and generation.
The worker stores the review position with the draft and keeps authorization
separate. Deleting extension data retires the draft. A user can explicitly
restart setup from the open tab.

The existing consent and legal controllers still authorize transitions. The existing
companion client owns pairing and readiness. Pages submit actions and render those
results; a remembered review position is never proof of consent or completed setup.

Opening setup focuses an existing setup tab rather than starting another ceremony.
Pairing begins only after an explicit action: Pair in setup, or Connect extension
in Bridge through the desktop port. The initiating port owns the attempt: closing
an observing Options page or switching apps does not cancel it; closing the owning setup
page or Bridge page does. Only its initiating port can issue the pairing Cancel
command. Only setup and the owning desktop port receive the comparison code, and
confirmation remains in Bridge. While a desktop port is connected, setup hides
its Pair button so Bridge alone starts pairing.

Pages refresh on events, not on a timer: the worker signals open pages when the
companion session changes, permissions change, the detected account changes, or
delivery progresses. A desktop page in the same browser starts setup through the
port, and the compact window returns to it when its step is complete.

A connected desktop does not imply active commercial authority or admitted analysis.
Readiness is requested separately through the existing authenticated companion path.
A stale, malformed, or unavailable response cannot produce a ready state.
The paired Full workspace shows desktop availability, secure connection, Full activation,
and analysis readiness separately; connection loss clears its ready indication. Status invalidations that arrive during a read trigger a follow-up. The local pairing port links each readiness reply to its request. The worker checks the current consent epoch, account and authenticated companion channel before returning it.

## Design details

Preview is a complete two-milestone path. The workspace offers **Review Full analytics**,
not a claim that setup remains unfinished. Full adds Connect and Activate milestones.
The mock's checked legal checkbox is not a default: actual acceptance records decide
which checkboxes are checked. Required disclosure text and instrument links remain.

The workspace's Clear link opens the data section in Options. Connection details also
open Options. Disconnect, revocation, and deletion require a scoped confirmation.
Desktop-stored messages are never deleted by the extension's data action.
During comparison, opening the desktop app is the primary action and Cancel remains secondary.

Loading keeps the heading and a status message visible. Lower-page navigation appears
only once its position is known. Settings rows without an available action are hidden.
Light and dark themes, narrow windows, keyboard focus, and reduced motion use the
existing static design system. No new palette or Bridge application shell is introduced.

The state and transition inventory is in `docs/ux-journey.json`.

## Qualification

After installing each package's pinned dependencies:

```sh
npm test --prefix extension
npm test --prefix frontend
npm run test:browser:surfaces --prefix extension
npm test --prefix tools/e2e-capture -- tests/popup-lifecycle.spec.mjs
node --test tools/visual-capture/*.test.mjs
node tools/visual-capture/capture.mjs artifacts/visual-capture
python tools/validate_ux_journey.py
python tools/validate_architecture_boundaries.py
npm run build --prefix extension
npm run audit --prefix extension
```

The surface suite renders the actual page scripts against synthetic runtime states.
The lifecycle suite opens the actual toolbar action and uses the production companion
client with an isolated loopback peer. Release qualification exercises the built
extension's real legal controllers and deletion/reacceptance flow. These are distinct
from a full production Windows/desktop/hosted end-to-end qualification.

The visual workflow runs surface interactions using its cached Chromium executable,
then captures actual extension, provisioning, and Bridge pages. The existing Windows
E2E suite keeps its consent, native permission, capture, and desktop-pairing checks;
its helpers follow setup and Options handoffs.

For a Full-mode source test, build with `--legal-release-bindings=<path>` and the
required packaged production public trust and engine resources. Generic builds
need no current live rule. Brain supplies signed parameter publications over the
authenticated companion connection; the worker independently verifies them.
Dynamic builds reject `--packaged-signing-rule` and unsigned static fallbacks.
Current delivery and installed qualification requirements are in
[ADR 0055](adr/0055-verified-signing-parameter-delivery.md).
The release-owned `app/core/customer-release.json` uses `ofca-customer-release/v2`.
`hosted_api_origin` selects the fixed HTTPS API origin. Browser ceremonies derive
each launch URL from that origin and the Provider-returned `entry_reference`;
there is no generic hosted sign-in page in this configuration.
`setup_transfer_receiver_url` optionally enables the same origin's explicit
`/public/onboarding/setup` receiving page. It does not supply ceremony authority.
An API-only configuration keeps browser ceremonies available while omitting the
receiver's extension messaging access. The checked-in configuration selects a
working integration target for development builds. Packaging and ZIP audits
reject that host. Supply a release file with `--customer-release-config`.
Public desktop and extension acquisition links are separate release
outputs and remain unset until approved artifacts exist.

When attaching Playwright to the dedicated debug profile, use
`chromium.connectOverCDP('http://127.0.0.1:9222', { noDefaults: true })`.
Default focus emulation changes browser-owned visibility facts. Product uses
observe-only capture and preserves the owned-helper recovery budget; do not
override visibility, reload a customer tab, or bypass current operation authority.

### Automatic recovery limits

Same-document navigation preserves the hook's confirmed creator and request order.
The worker fences URL/loading changes and immediately requests identity from the
current hook. Confirmed readers wait for that bounded proof, and capture admission
remains closed during the fence. The worker never restores authority from memory.
The same document's proof preserves an existing pairing attempt and runtime channel.
Observer status likewise requires proof from the same active document without
depending on a loading completion event.

Transient identity failures, a same-origin `/api2/` fetch or XHR 401, bfcache restore,
prerender activation and cross-tab withdrawal leave capture unconfirmed until a
fresh identity response. After a restore or an activation the page reports only that
it is waiting, and this doesn't withdraw the creator another tab has confirmed. Its
content script asks for its state again when the browser shows a preloaded page.
For each incognito flag the worker stores the latest time at which the site refused the
session, by a signed-out answer or a 401. A creator counts only if a request sent after
that time named it, whichever tab was refused and whether or not that tab is still open.
Any other identity failure stays with its page and gives way to a creator that another tab
with the same incognito flag names in a later request, unless its own page had named a
different creator. Without both times it keeps blocking.
Non-identity 403 responses do not end a session. Explicit
identity authentication refusal and a confirmed creator switch still invalidate
the companion. The worker decides this from the same stored times. Conflicting
confirmation or confirmed sign-out withdraws peer tabs with the same incognito flag and
retires their socket authority. Persisted withdrawal fences reject an old-epoch refresh
across worker restarts. Presentation-only account and profile accessors remain available
for unconfirmed states and grant no authority.

The extension reserves each automatic attempt in `chrome.storage.local` before
networking. If the socket reports an error before opening, the extension keeps
the previous failure count and retries after 1, 2, 4, 8, 16 and then 45 seconds.
Returning to a connected site's tab or an extension page can bring that retry
forward after five seconds.
A sleeping worker can retry on the existing minute alarm. Actual timing depends
on browser scheduling.

Other failures and short sessions keep the exponential delays with jitter and
the five-minute cooldown after six attempts. Focus, UI reads, alarms and worker
restarts cannot bypass that cooldown. The record holds a schema version, failure
count, next-attempt time and optional offline retry step. A stable connection
resets the budget after ten seconds.

History cancellation on session loss also backs off (3 seconds, doubling to a
60-second cap). A disabled wake cannot erase the failure streak. Independently,
the signer may automatically refresh a platform tab at most once per 15 minutes
and three times per rolling hour. The encrypted account partition records the
reservation before calling the browser, so an interrupted wake or worker/browser
restart cannot refund a possible refresh. Storage failure refuses the refresh.
These limits supplement the signer's existing inactive, unfrozen, draft-free
checks. Passive capture and previously saved data do not depend on a refresh.

The explicit setup reload also waits at most two seconds for the browser's
acknowledgement. A frozen background document cannot hold the shared setup/status
queue indefinitely, and a late acknowledgement never schedules a second reload.

Recovery regression coverage includes wake storms, short sessions, cancelled
bootstrap, creator changes, delayed capture fencing, real encrypted IndexedDB
worker termination, and SPA navigation through the built MV3 extension.

## Architecture impact

Architecture rationale:
Move multi-step work into extension-owned tabs. Keep capture, legal, pairing, and commercial authority in their existing controllers. Keep Bridge separate.

Potentially affected invariant dispositions:

capture-control-separation:
not affected
rationale: Preview emits only passive read metadata and has no platform mutation channel. All capture controls stay in the consent controller.

consent-authorization:
not affected
rationale: The same trusted-sender, active-mode authorization and generation-checked capture scope admit Preview updates. Deletion still drains admitted writes before clearing local state. Legal disclosure text is unchanged.

checkpoint-monotonicity:
not affected
rationale: No checkpoint mutation or ordering changes.

durable-agent-delivery:
not affected
rationale: Capture and outbox ownership are unchanged.

release-integrity:
affected

replay-idempotency:
not affected
rationale: No ingestion or replay identity changes.

snapshot-integrity:
not affected
rationale: No snapshot storage or validation changes.

Invariant / boundary actually affected:
release-integrity: extension packaging includes the new documents and bundles. The Agent UI trust boundary admits named extension pages and assigns commands to their owning surface; existing runtime authority remains unchanged. Bridge changes are presentation-only handoff guidance.

Safety evidence:
Extension unit tests cover sender restrictions, pairing ownership, consent, legal evidence, permissions, and recovery. Browser tests exercise Options, persistent setup, comparison, confirmation, deletion, and reacceptance. Deterministic artifact audits, dependency boundaries, journey validation, accessible state captures, and frontend tests cover the pages. Native Windows and release-matrix checks remain CI obligations.

## Preview count correction

Preview now counts unique observed activity in today and the preceding six UTC
calendar days. Source message dates and last-message dates determine inclusion;
loading older data does not make it recent. The workspace says Active chats and explains
that unopened history may be missing. Repeated reads, reloads and worker/browser
restarts do not add duplicate activity. Raw IDs are used transiently to derive local
HMAC tokens, and never retained in the Preview index. The bounded token index and
its key are cleared by the existing data controls. See ADR 0026 for retention,
capacity, account isolation and the amended Preview persistence boundary.

Approved legal disclosure copy is unchanged for review by the legal specialists.
For source qualification only, set `LOCAL_CUSTOMER_RELEASE_CONFIG` to an absolute
path containing a complete validated customer-release JSON document. Both the
secure setup link and hosted API origin come from that same document. Frozen
customer packages ignore this source override and use their bundled configuration.
