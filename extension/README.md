<!-- CODE-VERIFY: Verify capture behavior, persistence, signer behavior, permissions, and security boundaries against extension source, manifest, and build audit before editing. -->

# Browser extension

Conversation Analytics is a Chromium MV3 extension for creator-visible OnlyFans activity. It provides useful local metrics without requiring another application and can optionally connect to an analytics service running on the same computer.

## Standalone behavior

- Collection is off until the user enables it and grants access to OnlyFans.
- Preview mode records aggregate activity observations without storing message text or platform identifiers.
- Preview shows the last seven UTC days for the most recent creator account. It counts messages that loaded in this browser and flags partial counts.
- Preview can be paused and resumed in the extension. The desktop dashboard controls Full analytics while connected. The workspace offers Full pause and resume only after the worker confirms the desktop is offline. Extension data and optional permissions can be deleted in extension settings.
- The preview remains functional when the optional local analytics service is not installed.

## Optional local integration

Full analytics connects to the local analytics service running on the same computer. Pending message text lives only in the encrypted IndexedDB queue. A durable confirmation removes the corresponding events. Unconfirmed text expires seven days after the first local save. A closed browser cleans up on return. An expired or oversized message leaves a gap so later events can still be delivered. The browser retains comparison tags, bounded observations, chat metadata and deletion markers. Restoring an older desktop backup can lose messages that are no longer available at the source. Account binding, configuration, schema, and command checks are enforced by the command-capable product runtime.

The desktop app's page can open a browser port to the extension. It receives a coarse setup stage, can open the extension's own setup or Options page, and can start a pairing attempt it owns. It cannot accept terms, change mode, or grant permissions. After pairing, the desktop app can pause or resume collection and disconnect through the authenticated session; the extension applies these through its consent and companion controllers. While paused from Full, the extension keeps a control-only session that carries no activity. See [ADR 0045](../docs/adr/0045-desktop-led-extension-setup.md).

## Data flow

```mermaid
flowchart LR
    PAGE[OnlyFans page] --> EXTENSION[Extension]
    EXTENSION --> PREVIEW[(Local preview metrics)]
    EXTENSION --> OUTBOX[(IndexedDB outbox)]
    OUTBOX --> SERVICE[Optional local analytics service]
    SERVICE -->|acknowledgements and configuration| EXTENSION
```

With consent, the extension reads history from OnlyFans in the user’s existing browser session. It does not read or export passwords or authentication cookies. The extension includes the signing code. The desktop app delivers signed updates to the signing parameters. The extension verifies them before use, so compatible changes need no extension update. See [ADR 0055](../docs/adr/0055-verified-signing-parameter-delivery.md).

## Runtime variants

Chrome and Edge use one distribution build. The build maps `background-read-only.mts` to the manifest's `background.js`. The local command-capable worker has a separate entry point. Its command modules must stay out of every distribution bundle.

The read-only worker advertises four configurable capture and history capabilities plus two session capabilities for catch-up and signing parameters. Configuration reports cover only the four configurable capabilities. The wire names live in `contracts/capabilities.mts`. The local worker adds its command capability separately.

## Development and review

Use Node 22.18 or a newer supported version. From this directory, install with `npm ci`. The tests import TypeScript modules directly. Use explicit `.mts` imports for new browser modules. The TypeScript compiler checks types and esbuild emits readable JavaScript with stable entry names.

- `npm test` runs strict type checking, lint and the test suite. It rejects untyped first-party browser code and checks that every production module belongs to the strict project.
- `npm run check:architecture` checks import direction and cycles. Extension pages import message names from `contracts/browser.mts`. The worker decides which pages may send those messages.
- `npm run build` checks all eight entry graphs and produces the development artifact. `npm run audit` checks that artifact. The package audit inspects the ZIP contents.
- `npm run qualify:snapshot` checks 100,000 pending messages and a separate baseline of 100,000 deletion markers for ordering, frame size and memory use. `node qualification/preview-writes.mjs` measures the storage traffic from five duplicate observations at the Preview limit.

## Distribution and review

Chrome and Edge use one archive. The toolbar opens the persistent setup workspace. Options opens settings and can return to setup. Both pages receive a single status and legal snapshot. Only the worker saves scoped draft changes and authorizes capture transitions.

Use `npm run package:chrome --` with `--customer-release-config`, `--legal-release-bindings` and `--privacy-policy-url`. Public packages require an HTTPS link to the Windows installer. By default, the build and audit read `desktop-download.json` in this directory. For local checks with an external copy, pass `--desktop-download-config=<file>` to both commands.

The build writes the ZIP and a separate `technical-review.json` to the output directory. The report lists each script's inputs, its execution environment, permission owners and reasons, reviewer steps, data destinations, storage, dependencies and audit results. Its SHA-256 identifies the exact ZIP.

For internal checks, `node build.mjs --package --qualification --review-report` accepts the same release inputs without requiring the desktop download URL. This creates a qualification candidate only. Archive audits never repack a ZIP. Output uses a fixed local ZIP timestamp and sorted file names.

Use `npm run verify:release --` with the public inputs and all three executable paths. Supply Chromium 138 (`--chromium-min`), current Chromium (`--chromium-current`) and current Edge (`--edge`). Each run checks the same unpacked ZIP in a fresh profile. It exercises setup, Preview with fictional messages, worker restart and deletion. The test grants site access through the browser’s extension settings. It cannot certify native permission prompts.

The verifier records the measured browser versions, unpacked extension ID, source revision and archive digest. Promotion requires [separate acceptance evidence](qualification/README.md) from the Chrome and Edge stores for the same ZIP and revision.

To reproduce the browser checks with synthetic data, start from a clean checkout after `npm ci`. Supply the executable paths for the three browsers. Choose a new report file outside the extension folder.

```sh
npm run verify:release -- \
  --customer-release-config=tests/fixtures/customer-release.synthetic.json \
  --legal-release-bindings=tests/fixtures/legal-instrument-bindings.synthetic.json \
  --privacy-policy-url=https://legal-evidence.example.com/legal/privacy \
  --chromium-min="$CHROME_138" --chromium-current="$CHROME_CURRENT" --edge="$EDGE" \
  --qualification-report="$REPORT"
```

This mode runs headless, writes the report and discards the temporary package on success. It refuses acceptance evidence and cannot promote an archive.

Run `npm run compare:package` to see how the package from this checkout differs from the released one, or add `-- --from=<revision>` to start from another revision. Both packages use the same synthetic release inputs, so a difference comes from the code. CI writes both comparisons to the log and the summary of `web-build-and-test`.

Changes collect on `main` under the released version number. Raise the number only for a package that will be sent for review. After a store has accepted that package, set `released-package.json` to its version and source revision.

## Security boundaries

- The manifest requires access to `http://bridge.localhost/*`. The user chooses whether to grant access to OnlyFans and the optional `webRequest` permission.
- The extension can access only data and actions available to the signed-in creator session.
- The local service binds each extension connection to an authenticated creator account.
- Commands must pass account, session, configuration, and schema checks before execution.
- Raw platform responses, authentication cookies, signing rules, and upstream cursors are not exported by the extension.
- Packaged artifacts do not use remote executable code, debugger access, native messaging, or cookie permissions.

## Related documentation

- [Communication overview](../communication-spec.md) — extension/local-service protocol behavior.
- [Signer and bounded-state architecture](../docs/adr/0010-signer-history-acquisition-and-bounded-state.md) — history acquisition and synchronization decisions.
- [Testing](../docs/testing.md) — repository test and qualification entry points.
