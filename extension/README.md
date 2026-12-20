<!-- CODE-VERIFY: Verify capture behavior, persistence, signer behavior, permissions, and security boundaries against extension source, manifest, and build audit before editing. -->

# Browser extension

Conversation Analytics is a Chromium MV3 extension for creator-visible OnlyFans activity. It provides useful local metrics without requiring another application and can optionally connect to an analytics service running on the same computer.

## Standalone behavior

- Collection is off until the user enables it and grants access to OnlyFans.
- Preview mode records aggregate activity observations without storing message text or platform identifiers.
- The persistent setup tab shows rolling seven-day metrics labelled “Observed in this browser.”
- Preview can be paused and resumed in the extension. Connected Full analytics is paused and resumed in the desktop dashboard. Extension data and optional permissions can be deleted in extension settings.
- The preview remains functional when the optional local analytics service is not installed.

## Optional local integration

Full analytics connects to the local analytics service running on the same computer. Captured records are kept in an IndexedDB outbox until that service acknowledges them. Account binding, configuration, schema, and command checks are enforced by the command-capable product runtime.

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

Consented history reads use packaged signing logic for one validated platform revision. Requests are made to OnlyFans within the user’s existing authenticated browser session; the extension does not read or export raw passwords or authentication cookies. A revision mismatch fails closed and requires an extension update.

## Runtime variants

Chrome and Edge use one distribution build. The build maps `background-read-only.mts` to the manifest's `background.js`. The local command-capable worker has a separate entry point. Its command modules must stay out of every distribution bundle.

The read-only worker advertises four configurable capture and history capabilities plus two session capabilities for catch-up and signing parameters. Configuration reports cover only the four configurable capabilities. The wire names live in `contracts/capabilities.mts`. The local worker adds its command capability separately.

## Development and review

Use Node 22.18 or a newer supported version. From this directory, install with `npm ci`. The tests import TypeScript modules directly. Use explicit `.mts` imports for new browser modules. The TypeScript compiler checks types and esbuild emits readable JavaScript with stable entry names.

- `npm test` runs strict type checking, lint and the test suite. Remove each converted module from `qualification/legacy-sources.json`.
- `npm run check:architecture` checks import direction and cycles. Extension pages import message names from `contracts/browser.mts`. The worker decides which pages may send those messages.
- `npm run build` checks the six entry graphs and produces the development artifact. `npm run audit` checks that artifact. The package audit inspects the ZIP contents.
- `npm run qualify:snapshot` checks reconstruction and bounded frame sizes with 100,000 synthetic messages. `node qualification/preview-writes.mjs` measures the storage traffic from five duplicate observations at the Preview limit.

## Security boundaries

- OnlyFans and loopback host access are optional permissions granted through user actions.
- The extension can access only data and actions available to the signed-in creator session.
- The local service binds each extension connection to an authenticated creator account.
- Commands must pass account, session, configuration, and schema checks before execution.
- Raw platform responses, authentication cookies, signing rules, and upstream cursors are not exported by the extension.
- Packaged artifacts do not use remote executable code, debugger access, native messaging, or cookie permissions.

## Related documentation

- [Communication overview](../communication-spec.md) — extension/local-service protocol behavior.
- [Signer and bounded-state architecture](../docs/adr/0010-signer-history-acquisition-and-bounded-state.md) — history acquisition and synchronization decisions.
- [Testing](../docs/testing.md) — repository test and qualification entry points.
