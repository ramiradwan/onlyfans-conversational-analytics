# Extension release verification

<!-- CODE-VERIFY: Check build.mjs, signer-release.mjs, verify-release.mjs, release.spec.mjs, and acceptance-evidence.mjs before changing commands, artifact gates, browser requirements, or acceptance claims. -->

Run `npm ci`, `npm test`, and `npm run check:architecture` from `extension/`.
Install the pinned automation browser with `npx playwright install chromium`.

`build.mjs` owns the Chrome 138 target, output isolation, deterministic compilation,
read-only graph, dependency integrity and exact ZIP audits. `--outdir=<directory>`
selects a fresh candidate directory. A failed candidate is never promoted over an
existing release. Package and manifest versions must agree. The connector archive
and release coordinates are pinned in `signer-release.mjs`. The build checks
the installed connector against that archive. The verifier rejects raw signing
rule overrides.

## Compare a candidate

The manual `Compare release packages` workflow takes the full commit on
`main` and compares it with `released-package.json`. To run it locally, use
a clean checkout, install the locked dependencies in `frontend/` and
`extension/`, then run this from `extension/` with a fresh output path.

```sh
npm run compare:package -- --inventory=/path/outside/checkout/comparison.json
```

The file identifies both sources, the candidate tree and the SHA-256 of
each ZIP and entry. It includes both manifests, connector versions, browser
bundle inputs, declared destinations, local Vite inputs and desktop packaging
rules. Both builds use the same synthetic settings. The input lists cover
the browser and frontend builds only. Check actual destinations, the signed
package and the installed desktop inventory separately.

Before tagging a Windows release, commit the approved link in
`extension/desktop-download.json`. Make sure the audit workflow uses the same
link. External files are for local checks only.

To keep the checkout clean, copy `desktop-download.json` from the extension
directory to a location outside the checkout.
Set `desktop_app_download_url` to the HTTPS address of the Windows installer.
Set `DESKTOP_DOWNLOAD_CONFIG` to the path of that copy. The build and audit
use the same file. Only internal qualification can omit the link.

Supply the release configuration and all three executable paths. For example,
with the corresponding environment variables set in PowerShell, run

```powershell
npm run verify:release -- `
  "--customer-release-config=$env:CUSTOMER_RELEASE_CONFIG" `
  "--desktop-download-config=$env:DESKTOP_DOWNLOAD_CONFIG" `
  "--legal-release-bindings=$env:LEGAL_RELEASE_BINDINGS" `
  "--privacy-policy-url=$env:PRIVACY_POLICY_URL" `
  "--chromium-min=$env:CHROMIUM_138" `
  "--chromium-current=$env:CHROMIUM_CURRENT" `
  "--edge=$env:EDGE" `
  "--acceptance-evidence=$env:ACCEPTANCE_EVIDENCE"
```

The runner requires a clean source revision. It runs unit tests and architecture
checks, packages into a fresh directory, audits that ZIP, extracts its allowlisted
files and runs Playwright on the extracted artifact in all three browsers.
It checks the ZIP digest again before promotion. Releases are retained under
`dist/release/<sha256>/` with their reports; an earlier release is preserved.
Failed candidates remain at the printed temporary path for investigation.

## Automated checks on the shared ZIP

Each run starts with a fresh, offline profile and checks the toolbar listener.
Current Chromium opens setup from the toolbar. Chromium 138 and Edge use Options.
Edge runs headless. Set `OFCA_HEADLESS=1` to run Chromium headless too.

The test checks that analytics starts off, declining Preview keeps it off and
setup records each choice without making HTTP requests. It deletes the choices
and repeats setup in the same worker. Edge also checks that the draft survives
a worker restart. Network observation begins after launch.

For Preview, the test grants site access through the browser’s extension settings
in this profile. It uses the setup button and counts messages from a fictional
page served by the test. It restarts the worker, checks the counts and deletes
the extension data. The test verifies that the counts and optional access are gone.
The ZIP and its manifest stay unchanged.

The technical report records `minimum`, `current` and `edge` results with their
browser families, measured versions and source revision. The shared store
manifest omits the development public key because Edge rejects it. The ZIP
retains that key in build metadata to check the pinned Chrome ID. Each browser
loads the exact extracted ZIP, so its unpacked ID must match the extraction
path. These runs record `permission_prompt: "synthetic"`. Store installations
use the IDs assigned by the stores.

## Installed acceptance

Promotion requires separate results for Chrome 138, current Chrome and current
Edge from their respective stores. Use the same ZIP, revision and measured
major versions. Exercise native permission prompts and the production companion
without bypasses. The verifier uses `PYTHON` (default `python`) to load the
desktop app’s store IDs from `app/core/trusted_extensions.py`.

The acceptance document uses schema `ofca-extension-release-acceptance/v3` and
contains `artifact_sha256`, `source_revision`, `tester`, `performed_at`,
`companion_version`, `companion_transport` (`ws://127.0.0.1:17871/ws/agent`),
`cryptographic_session` (`Noise_KK_25519_ChaChaPoly_SHA256`),
`pairing` (`verified_grants_and_comparison`), `ambient_credentials` (`absent`),
`authentication` (`verified`),
`permission_prompt` (`native`), and `bypasses_used` (`false`). Its `browsers` array
contains `{ family, major, extension_id, installation: "store", scenarios }` for
each run. Use only these five fields. Choose `chrome` or `edge` for `family`.
Include each scenario exported by
`acceptance-evidence.mjs` exactly once as
`{ id, result: "passed", evidence: "<report reference>" }`.
The report hashes and retains this document alongside the ZIP.

Each browser must include `scoped_live_history_deduplication_and_reconstruction`. Its evidence records the account operator's explicit authorization and traversal bounds, observed conversation and message counts, duplicate-handling results, and reconstruction after an interruption. Identify the exact ZIP digest and browser version in that record.

Keep account identifiers and raw platform data out of public reports. The evidence reference must point to the recorded live run; synthetic pages, signer fixtures and module-level browser tests do not satisfy this scenario. Missing evidence for any run blocks promotion.

Without acceptance evidence the runner executes the automated checks, retains the
candidate, then fails promotion. Use that candidate for the recorded tests and
rerun with the resulting evidence. Production inputs must be used for production
acceptance; synthetic legal/signing fixtures only validate implementation.

Full capture requires a validated platform-to-companion account mapping and an
authenticated Noise session with the provisioned, locally approved Brain key.
The extension fails closed while either dependency is absent. The WebSocket
upgrade carries no cookies, authorization header, or credential subprotocol.
Bridge stays at `http://bridge.localhost:17871`; its browser security is a
separate architecture boundary. See [companion transport](../../docs/companion-session-transport.md).

`companion-origin-browser.mjs` loads the packaged WASM under the production CSP
and verifies cookie isolation and refusal of a hostile listener on port 17871.
`companion-production-browser.mjs` runs the production client and Brain routes
with pinned, reconstructable test grants and their declared verifier clock. It
checks code comparison, local approval, encrypted authentication, storage access,
config retrieval, rotation, browser restart, revocation, and 512 KiB records in
both directions. These test tools
never enter the shipped artifact or replace exact-ZIP production acceptance.
Both browser gates run on Chrome 138 and current Chromium. Set `PYTHON` to the
test interpreter with `requirements-dev.txt` installed, then run from `extension/`:

```powershell
node qualification/companion-origin-browser.mjs <browser-executable> <origin-report.json>
node qualification/companion-production-browser.mjs <browser-executable> <session-report.json>
```
