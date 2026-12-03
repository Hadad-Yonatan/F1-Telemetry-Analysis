# Design — F1 25 Telemetry local app

Status: coordinator-approved direction (2026-12-02, delegated in-task authority).
Source of truth for tokens: `src/f1_telemetry/library_assets/library.css`.
Product truth lives in `PRODUCT.md`.

## Direction: "Pit board"

The driver reads the app the way they read a pit board held over the wall: one
terse, high-contrast state plate and a few large figures, legible at a glance
between runs. It refuses the generic admin dashboard (side rail of icons, KPI
cards, grey ground with one blue accent). The world lends only type, palette,
density and one signature move; navigation, controls, tables and forms stay
standard web components.

Mode: Operate. Scanability, consistent states and honest data outrank expression.

## Signature move: the status board

- A **plate** carries the state word: `Ready`, `● Rec`, `Check`, `Saved`,
  `Passed`, `Timed out`, `Interrupted`, `Failed`, `Offline`, `Unknown`.
  Uppercase, condensed, never longer than two words.
- **Record** shows the full board: plate + human state, traffic line, a hero
  elapsed figure, received/recorded packets, payload, saved file, then actions.
- Every other full-app page shows a **slim strip** under the navigation with
  the same plate, elapsed time, packet count, and a link back to Record. It is
  read-only; mutations live only on Record.
- The board's frame/strip colour carries state; the words always carry it too.

| State | Plate | Frame / strip |
|---|---|---|
| idle | outline, secondary ink | neutral line |
| waiting / connected / stopping / probe | outline, primary ink | live tint (recording) |
| recording, receiving | filled `--live`, white text, pulsing dot | `--live` 2px |
| recording, stale (>3 s silence) | still `● Rec` | `--attention` 2px; traffic line in attention ink |
| busy (verify, analysis, index rebuild, demo, cache clearing holds the lease) | outline, primary ink; the work's own word (`Verify`, `Analyse`, `Index`, `Demo`, `Cache`, else `Busy`) | neutral line; the reason names only real cancel places |
| saved / completed | filled `--done` | muted done |
| timed out / interrupted / cancelled / unreachable | filled `--attention` | `--attention` |
| error / buffer full | filled `--live` | `--live` |

## Colour

Strategy: restrained board palette plus state colours with fixed jobs.
Dark is primary (desk beside a TV/monitor, often dim room); `prefers-color-scheme:
light` swaps ground and ink. The masthead stays board-black in both schemes.

| Token | Dark | Light | Job |
|---|---|---|---|
| `--ground` | `#111317` | `#f2f3f5` | page ground, inputs |
| `--plate` | `#181b20` | `#ffffff` | boards, panels, tables |
| `--plate-2` | `#1f232a` | `#eceef1` | row hover |
| `--line` / `--line-strong` | `#2a2f37` / `#414854` | `#d6dae0` / `#aeb5bf` | rules, outlines |
| `--ink` / `--ink-2` | `#eef1f4` / `#aab2bd` | `#121418` / `#4b535e` | text / secondary |
| `--mast` | `#0a0b0d` | same | masthead |
| `--attention` / `--attention-ink` | `#ffd23f` / `#ffd23f` | `#ffd23f` / `#7a5300` | focus, current nav, warnings, step numbers |
| `--live` / `--live-ink` | `#d92d27` / `#ff7a73` | `#d0211b` / `#b3150f` | recording, Stop, errors |
| `--done` | `#3fcf7c` | `#18864a` | saved, passed |
| `--reference` | `#57d9b6` | `#00735c` | reference lap channel |
| `--comparison` | `#ff986f` | `#bc3908` | comparison lap channel |
| `--delta` | `#d5a3ff` | `#6d28a8` | time delta channel |

Channel colours are identical to the standalone report (`html_assets/report.css`)
so the embedded report and app read as one system. Channels are always labelled
by name. Measured contrast: body and secondary text 7–16:1; plate text ≥4.6:1.

## Type

- **Barlow Condensed** 600/700 (bundled, OFL): headings, navigation, plates,
  buttons, table headers and every figure. Figures are tabular.
- **Atkinson Hyperlegible** 400/700 (bundled, OFL; also used by the report): body
  text, labels, descriptions.
- System monospace only for real data identifiers: filenames, dates, versions,
  paths, hashes.
- Scale: h1 `clamp(2.25rem, 4.5vw, 3.25rem)`; h2 1.5rem; hero elapsed
  `clamp(3.75rem, 9vw, 6rem)` (4rem narrow); figures `clamp(1.5rem, 2.6vw, 2rem)`;
  body 1rem/1.55; secondary .875–.9375rem. Body measure ≤ 70ch.

## Formatting

Elapsed `m:ss`, or `h:mm:ss` from one hour. Counts grouped (`12,858`). Payload in
decimal units (`15.5 MB`; exact bytes in the tooltip). Operation start as local
clock time. Modes as words (`Time Trial`). Unknown values read `Unavailable` or
`—`, never zero.

## Layout and components

- Shell width `min(76rem, 100% − 2×gutter)`, gutter `clamp(1rem, 3vw, 2rem)`.
- Masthead: brand left, primary nav right (Record, Sessions, Analysis,
  Settings); current page has `aria-current="page"` and a 3px attention underline.
  Below 640px the nav becomes an equal four-column row under the brand.
- Skip link first in tab order; `main` is focusable.
- Buttons: primary = ink plate with ground text (hover attention); secondary =
  outline; Stop = live outline, filled live while an operation is active; quiet =
  text. Minimum height 2.75rem.
- Panels/boards radius 10px, inset 1px line; one soft shadow only on the Record
  board. Tags (`Later update`, `Read-only for now`) are outlined, never buttons.
- Tables sit in a plate with a scroll container; long first-column names wrap.
- Sessions filters: a disclosure with an active-filter count in the full app;
  expanded in the standalone library server.
- Sessions in the full app starts with **Recordings** (the raw inventory): inline
  search/state/track/show filters, a table with Unknown for unverified metadata,
  state words (Unverified, Verifying, Verified, Invalid + reason, Interrupted,
  Recording) and analysis words (Unanalysed, Analysis ready, Analysis failed).
  A running verification shows an attention-framed panel with a `Verify` plate,
  stage, elapsed time, record/byte counts (no percentage) and Cancel.
- The Sessions operation panel names the running operation in its own words:
  `Verify`, `Analyse` or `Index` plate ("Rebuilding the session index"), with
  stage, elapsed time and that operation's own counts; an unknown operation reads
  `Busy` with no Cancel. The Analysed sessions list refreshes in place when a
  result or rebuild finishes and is `aria-busy` while it does.
- Channel legends: the Analysis page carries the full key; Choose laps and the
  Workspace carry a compact inline key (swatch + `Reference lap`, `Comparison
  lap`, `Delta`) from one shared template. Names never change between pages.
- Below 640px the Sessions tables (Recordings and Analysed sessions) stack one
  block per row; each value keeps its column name, as the workspace tables do.
- Loading states say what is loading in words (`Loading recordings…`), error
  states say what failed and offer Try again or a reload link, disabled controls
  stay visible at reduced opacity with `not-allowed`, and every focusable element
  shows the 2px attention focus ring on keyboard focus.
- Placeholders for later features state plainly what is not available and link
  only to working features. No disabled fake controls.

## Motion

One authored motion: the recording dot pulses (1.6s). State frames and nav
underline ease over 200–300ms. `prefers-reduced-motion: reduce` removes all
animation and transitions.

## Launch

The app opens from **Start F1 Telemetry.command** (see `docs/launcher-v1.md`);
it has no splash or launch screen of its own. Quitting is a launcher action, not
an app button, so an accidental click can never end a session.

## Security constraints the design must keep

Full-app pages load only same-origin scripts/fonts/styles (no inline script, no
external requests). The report frame stays sandboxed without same-origin access.
Render the CSRF token only on pages that host mutations (Record, and Sessions
for recording rename/archive/verify); never add mutations to the status strip.
