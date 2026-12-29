# Design: F1 25 Telemetry local app

Direction: **plain** (2026-12-29). It replaces "strip map", which the owner found noisy.
Tokens live in `src/f1_telemetry/library_assets/library.css`; the downloadable report has its
own in `html_assets/report.css`. Product truth is in `PRODUCT.md`.

## Direction

The app answers one question: where did this lap lose time? The answer, its charts and the
way to another lap fit on one screen. Everything else is one step away or gone. The page is
neutral; colour is kept for data.

Before adding anything, name the decision it helps the driver make. If there is none, leave
it out or put it in "All lap data".

## Principles and acceptance criteria

| Principle | Check |
|---|---|
| Answer first | At 1440 × 900 the losses and all five charts are visible together; on a phone the losses come before the charts |
| One lap at a time | The page compares one lap with the reference; tabs switch laps and keep the zoomed stretch |
| Few numbers | Five losses, two observations each, three figures when opened; whole metres and km/h |
| One next action | At most one filled button per recording; the rest is in its ⋯ menu |
| Silent when fine | A status appears only when something runs or is wrong |
| Truth over polish | No invented numbers or corner names; unknown reads `Unknown`, `No time` or `—`, never zero |
| Nothing typed is lost | A rejected value stays in its field; polling never rebuilds an unchanged list |
| Fits the space given | No sideways page scroll from 320 to 1440px |
| Works by keyboard and touch | Visible focus on every stop; controls at least 28px high; text at least 4.5:1 |

## Colour

Follows the OS light or dark setting. White or near-black ground, black or white actions,
hairlines instead of boxes. Data has three colours: grey for the reference lap, blue for the
compared lap, red for lost time. Red also means recording, Stop and errors; yellow means
attention and the demo banner. Colour never carries meaning alone.

## Type

Overpass (variable, bundled, SIL OFL) for everything, with tabular figures. System monospace
only for paths and command options. U+00B7 is excluded from the font range because its
kerning swallows the following space.

## Shell

One top bar: Sessions, Record, and Settings at the far end. A status strip appears below it
while a recording, check or background job runs, or when the app cannot be reached. It is
read-only and links to where the work can be stopped.

## Components

- **Sessions**: one list. Name, track, date, one action. Saved analyses imported without a
  recording are under "All saved analyses".
- **Loss**: place, observation, time. Opening it zooms the charts and marks the map.
- **Charts**: SVG, one shared cursor, readings beside each chart's name, no legend per chart.
- **Map**: as seen from above, never mirrored.
- **Tables** stack with labels on narrow screens; reference numbers stay tables.
- **Messages** say what happened and what to do next, beside the control concerned.

## Motion

The recording dot pulses. Nothing else moves. `prefers-reduced-motion` stops it.

## Constraints the design must keep

Same-origin scripts, styles and fonts only; no inline script or style, so chart geometry uses
SVG attributes. The report frame stays sandboxed without same-origin access. The CSRF token
appears only on pages that host changes. No placeholder controls. Demo pages always carry
"Synthetic demo — not real telemetry".
