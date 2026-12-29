# Design: F1 25 Telemetry local app

Direction: **strip map** (2026-12-29). It replaces the earlier "pit board" look.
Tokens live in `src/f1_telemetry/library_assets/library.css`; the report repeats the
data colours and font in `html_assets/report.css`. Product truth is in `PRODUCT.md`.

## Direction

A roadbook draws a route as a straight strip and marks what happens along it. The app
does the same with a lap: one line per compared lap, drawn to distance, with a numbered
block wherever time was lost. The number leads to the ranked list, and the list leads to
the charts. Route-sign green carries navigation and the next action; the map sheet
behind it stays quiet. Everything else is a standard web component.

Mode: Operate. Finding the next action and reading data outrank expression.

## Principles and acceptance criteria

| Principle | Check |
|---|---|
| Show the answer beside its evidence | At 1200px and wider the ranked losses and the charts share the screen, and "Show on charts" leaves the reader's place in the list |
| One obvious next action | At most one filled button per recording row; everything else is under More |
| Newest first | A recording just saved is the first row of Sessions |
| Truth over polish | No invented numbers, percentages or corner names; unknown reads `Unknown`, `Unavailable`, `No time` or `—`, never zero |
| Nothing typed is lost | A rejected value stays in its field; status polling never rebuilds a list that has not changed |
| Fits the space given | No sideways page scroll at 320, 390, 834, 1000 or 1440px; no number breaks across lines |
| Works by keyboard and touch | Visible focus on every stop, never under the bottom bar; controls at least 36px high; body text at least 4.5:1 |

## Colour

Follows the OS light or dark setting. Colour never carries meaning alone.

| Token | Light | Dark | Job |
|---|---|---|---|
| `--ground` / `--surface` / `--sunken` | `#edf1ee` / `#ffffff` / `#e2e8e4` | `#101a1c` / `#18262a` / `#0b1315` | sheet, panels, wells |
| `--ink` / `--ink-2` | `#14262b` / `#4a5c60` | `#edf4f2` / `#a9bab9` | text, secondary text |
| `--sign` / `--accent-ink` | `#00573c` | `#00573c` / `#7fd6b0` | navigation and primary action / links |
| `--live` | `#c4201b` | `#d4322b` | recording, Stop, errors |
| `--warn` | `#f5c93b` | same | attention, demo banner |
| `--reference` | `#0b5fb8` | `#6db3ff` | reference lap, thin line |
| `--comparison` | `#b3360a` | `#ff9063` | comparison lap, thick line, loss blocks |
| `--delta` | `#7a2fa8` | `#d2a2f5` | time difference |

## Type

Overpass (variable, bundled, SIL OFL), drawn from highway signs, for everything. Figures
are tabular. System monospace only for paths and command options. U+00B7 is excluded
from the font range because its kerning swallows the following space.

## Shell

- 1200px and wider: green sidebar with labels and the recorder status at its foot.
- 720 to 1199px: icon-and-label rail.
- Below 720px: recorder status on top, four-item bottom bar. Scroll padding keeps
  focused controls clear of the bar.
- Recorder status is on every page except Record, is read-only and links to Record.

## Components

- **Buttons**: filled green = the next action; outline = alternative; text = minor;
  filled red = Stop. While something runs, Stop is the only action on Record.
- **Recording row**: name, track, when, state, results, one action, More (verify,
  rename, archive). "Verify and analyse" runs both steps.
- **Lap table**: official time, strip, sector and lap differences. The strip is hidden
  from assistive technology because the ranked list beside it says the same in words.
- **Tables** respond to their container, not the screen. Record-like tables stack with
  labels; reference numbers (`numeric-table`) stay tables with a fixed first column.
- **Detail pages** show named facts with units; raw stored values are in a disclosure.
- **Messages** say what happened and what to do next, beside the control concerned.
- **Report**: comparison summary, charts with map and cursor values, loss regions, then
  supporting data. Saved reports are immutable, so older ones keep their old look.

## Motion

The recording dot pulses; state changes ease over 150 to 200ms.
`prefers-reduced-motion` removes both.

## Constraints the design must keep

Same-origin scripts, styles and fonts only; no inline script or style, so data geometry
uses SVG attributes. The report frame stays sandboxed without same-origin access. The CSRF
token appears only on pages that host changes, never because of the recorder status. No
placeholder controls. Demo pages always carry "Synthetic demo — not real telemetry".
