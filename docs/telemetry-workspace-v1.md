# Telemetry workspace v1

`/workspace/<bundle-id>` in the local app opens one analysis result: the
existing verified `report.html` embedded in the app, with app controls and
the result's identity outside the report frame. Result links in Sessions
("Open analysis"), the Choose laps page (result list, "Show result",
"Open analysis") and finished-analysis messages open the workspace. The
library-only server keeps `/reports/<bundle-id>` unchanged.

## What the page shows

- The recording's display name (or file name), track, reference lap and
  compared laps. The recording is matched read-only by the bundle's capture
  SHA-256 against verified recordings in the app-state database.
- "Laps in this result": the reference and each compared lap with the
  official lap time and official delta, read from the library index
  (`laps.official_lap_time_ms`, `comparison_json.official_delta_s`). They are
  backend values formatted as the report formats them (`m:ss.mmm`,
  `+0.000 s`); nothing is computed in the browser.
- Data availability: no indexed motion result, a missing track map (no usable
  timing-line anchor) and no shared valid motion samples are each stated, as
  is a track layout without corner calibration (loss regions in metres). The
  report itself is unchanged and still labels such tracks in metres.
- Controls: Back to session (`/sessions/<bundle-id>`), Change laps
  (`/analysis/<capture-id>?reference=R&compare=a,b`, preselecting this
  result; shown only when the result belongs to a verified recording in this
  app) and Download offline report (the verified `report.html` as an
  attachment, byte-identical to the embedded document).

## Isolation

The frame is `sandbox="allow-scripts allow-downloads"` (no
`allow-same-origin`), loads `/artifacts/<bundle-id>/report.html?embed=1` and
receives the existing artifact CSP (`sandbox allow-scripts allow-downloads;
default-src 'none'; connect-src 'none'; …`). The report therefore runs in an
opaque origin, cannot read the app page, cookies or the mutation token (the
workspace page carries no token) and cannot make network requests; app
mutations additionally require same-origin `Origin` and the CSRF token. The
workspace page itself uses the app CSP plus `frame-src 'self'`.

## Reuse

Charts, track map, shared cursor, zoom and reset, comparison switching and
loss-region navigation are the report's own; the workspace adds no chart or
analysis code and does not change `html_report.py` or `html_assets/`. The
report scrolls inside its frame, which fills most of the viewport; the page
has no horizontal overflow at 1440×900, 1280×800 or 390×844. Keyboard users
Tab from the controls into the frame and use the report's keys (arrow keys,
Home/End, Escape).
