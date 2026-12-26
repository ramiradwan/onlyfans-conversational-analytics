<!-- CODE-VERIFY: Check intent-contracts.ts, generate-theme.ts, token-consumers.ts, chart-qualification.ts, createTheme.ts and package scripts before changing these rules. -->

# Bridge intent tokens

Author tokens in `tokens.json`. Do not edit generated TypeScript, CSS, or the marked token blocks in the shared extension stylesheet.

`tier2.intents` owns product meaning in each color scheme. Its `_intent` references share policies from `tier2._intentContracts`. The generator validates those records before removing metadata. `tier2.colorSchemes` is a checked compatibility adapter; its color fields must reference the corresponding intent paths.

Palette intents require authored `main`, `light`, `dark`, and `contrastText` values. Generation validates the foreground choice; it does not select one. Named role groups hold text, surfaces, communication, sentiment and chart colors.

## Use the roles

MUI adapts action intents to `primary` and `secondary`, and feedback intents to `success`, `warning`, `error` and `info`. Use `measurement` for measured values. Existing `accent` and `calm` names remain deprecated compatibility adapters. New application consumers of their palette paths fail validation; the adapters remain available for compatibility.

Components use `theme.vars.palette` or semantic `sx` paths. Static surfaces receive `--dipsy-intent-*` variables. Existing `--dipsy-color-*` variable names remain compatible and resolve through the active intents.

The reserved color family stays outside runtime tokens and generated styles. The generator rejects aliases and reuse of its reserved field color. The chart opportunity role and the opportunity metric icon both use measurement jade. The fourth categorical slot uses slate. Chart marks retain their 3:1 qualification. The tone chart has no color for tone as such. A mark has the color of its word, so a score close to zero is neutral. The line is neutral, and the area is the positive color above zero and the negative one below, both at `toneAreaOpacity`. The marks, the line and the zero line are qualified on paper and on both areas over paper.

## Color validation

Author design colors in OKLCH. Essential roles require sRGB and color-independent meaning. Display-P3 is allowed only for explicitly decorative policies; this batch introduces no P3 colors.

Color.js runs only in build tooling and tests. Gamut checks preserve the existing `5e-4` linear-channel rounding tolerance. Contrast checks composite translucent colors over their stated backgrounds before measuring relative luminance. Generated color strings are not gamut-mapped or rewritten.

Durable color roles require named tokens, not runtime `var()` or mixing expressions in their source values. Declared transient operations remain available through MUI native color. Do not call `augmentColor()` in the Bridge adapter or import validation modules into application code.

## Regenerate and check

From `frontend/`:

```sh
npm run sync:static-tokens
npm test
npm run build
npm run typecheck:design-sync
npm run check:unused
```

The generator checks token-reference provenance, policy shape, gamut, required contrast pairs and reserved consumer references. Component tests and browser captures still verify labels, interaction, focus, reduced motion and the rendered result; metadata is not an accessibility certificate.

`tests/fixtures/theme-appearance-baseline.json` pins the legacy exports and static declarations from `4510a838a125744bb8dadaff977f7239791da663`. Change it only with a separately reviewed visual change. Do not refresh it to make an unintended difference pass.

## Pleasure Pass foundations

Warm neutrals and jade now carry surfaces, measurements and primary actions. Light and dark values are authored independently. The `brand` intent preserves the existing violet mark separately from actions.

Space Grotesk is bundled locally for tabular KPI numbers, codes and finding values. Existing numeric variants include `kpi`, `metric` and the numeric captions. Inter covers prose, titles, finding headlines and labels. Design previews load both local font packages.

Use `Panel` emphasis to distinguish the one dominant surface from secondary content and quiet rows. Status styling preserves labels, feedback meanings and live announcements. This phase adds no revenue display, first-insights ceremony or readiness transition.

The historical appearance fixture is unchanged. Compatibility checks retain its brand, layout, shape, static prose and motion constraints. Palette, effects and numeric typography are deliberate changes covered by Pleasure Pass tests and browser captures.

## Review contracts

The desktop rail uses opaque paper. Its item width derives from the rail width and the difference between surface and control radii. Tooltip colors and both brand tiles use shared intents.

One rule in `createTheme.ts` covers everything that can be clicked. The hover and pressed colors are transparent tints of the text color, laid as a background image over whatever fill an element has, so selection stays visible under them. Solid accent fills take the next step of their color instead. Keyboard focus has the hover tint and the ring of `theme.focusVisible`. A component adds no hover, pressed or focus colors of its own, and lint refuses `:hover` outside this rule, because a tap would leave its color on a touch screen. `button-states.css` says the same for the buttons of the setup and extension pages, under a key as well as under the pointer. A surface where the tints don't work sets `--bridge-palette-action-hover` and `--bridge-palette-action-pressed` on itself. The fill of a chosen segment lies further from its track than a neighbor does when it is pressed. The link to the open page or section has a deeper fill of its own, `action.current`, and generation requires a visible distance from the canvas and from paper. Generation requires 4.5:1 for secondary and selected text under both tints on the canvas, on paper and on the subtle and selected fills, and for selected text under the pressed tint on a chosen segment and on `action.current`. `tools/visual-capture/interaction-contracts.mjs` measures the rendered result.

Motion keyframes live in the token source and run through `presentationMotion.ts`. Arrivals use transform and opacity only, last at most the spatial duration including delay, and stop under reduced motion. The healthy app status settles once; shared section statuses do not animate by default.

The header remains 72px and opaque. Dashboard and Stored messages glows remain outside the approved glow scope. Do not infer a freshness status for Stored messages or a tone column for Topics from the reference template; their current data does not provide those fields.

The visual workflow records computed review measurements in `review/acceptance.json`, including rail geometry, state contrast, focus restoration, extension brand parity, numeric roles, aligned topic tracks and reduced-motion behavior. Its checks supplement the ordinary screenshot matrix; neither replaces visual review.

## Static surfaces

Setup and Options load local Latin Inter and Space Grotesk from the same pinned Fontsource packages as Bridge. `static-fonts.ts` embeds the WOFF2 bytes and redistribution notices in their existing CSS, copies the measured fallbacks from `src/index.css`, and generates early font preloads. Both pages preload Inter and the numeric face. No new runtime route, external font request, or JavaScript font gate is required.

Run `npm run sync:static-tokens` after changing the font source or static roles. Do not edit the `static-fonts` or `static-font-preloads` blocks directly. The old font-stack variable remains compatible; the new UI and numeric variables include the bundled fallback faces.

The native bundle generator writes `desktop/shell/onboarding-theme.css`, the pinned Latin Inter WOFF2, and the matching SVG masks under `desktop/shell/onboarding-icons/`. The stylesheet carries the redistribution notices and resolves both fonts and masks relative to itself under the native same-origin policy.

Static feedback fields use named, opaque colors. Healthy settled cards use paper and state readiness once in the task heading. Hover, focus, disabled controls, dominant cards and quiet navigation retain separate meanings. Popup disclosures keep their wording and structure. Setup continues to use its existing controller and validation rules.

The visual workflow includes `static-surfaces/acceptance.json` and fold/full screenshots. Setup fixtures are rendered by the existing controller with synthetic responses; they qualify presentation, not signed-grant authority. The checks verify actual rendered fonts, first-frame canvas color, layout shifts, keyboard focus, disclosure visibility and narrow overflow. They retain the limits in `stability-contracts.mjs`; Bridge's separate production-boot diagnostics remain unchanged.

Operational copy names the current task once. Setup feedback appears beside the active control only after a check or failure. Completed steps stay compact. Recovery guidance names an existing route. Use periods, not semicolons. Protected disclosures retain their substance, structure and prominence. The only disclosure edit in this pass replaces a semicolon with a period.

## Onboarding presentation

`OnboardingCard` opts into the dominant surface and composition padding. Static consumers can use the same classes. Use the 40 px spot for the optional head, the action row for an occupied control swap, and the trailing status for updates. Put unsolicited additions last or in an overlay. The owner continues to choose the content and its order.

Keep the 1440 px copy budget at one title line, two body lines and one status line. At narrow widths and increased text size, allow natural wrapping. Give system-driven replacements the same occupied size or a separate surface. The action swap key restarts the opacity animation while the outer action stays mounted.

Neutral surfaces carry spots. The statuses in Settings and on the Dashboard are plain text with a dot (`StatusText`), so they don't look like controls. Jade marks progress and actions. Use warning ink for the icon of a `StateCard` that says what failed, and error ink for the icon of an `OnboardingStatus` that reports an error and for the destructive confirmation action. Apply the surface glow in the first-finding consumer.

Arrival and status changes use 200 ms, control swaps use 180 ms, and value bars use 240 ms. The pending arc rotates in one second. Reduced motion shows the final pose of each primitive and a static arc.
