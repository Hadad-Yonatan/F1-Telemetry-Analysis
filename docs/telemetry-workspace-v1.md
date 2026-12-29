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
  app, otherwise a note gives the actual reason: no verified recording in this
  app, no compared laps, or the app's recording list could not be read — in
  that last case the page still opens, without the recording's name) and
  Download offline report (the verified `report.html` as an
  attachment, byte-identical to the embedded document).

## Findings (Task 8)

Below the lap table the workspace explains where time went, using only values
the analysis already produced (`app_workspace.py` selects, orders and formats
them; nothing is computed in the browser and no analysis math or schema
changed):

- **Sector differences**: each compared lap's `sector_deltas_s` (official
  sector times, `+` slower).
- **Where time was lost**: each compared lap's `loss_regions`, largest
  `time_loss_s` first (ties in track order). Labels are the report's own: the
  corner-catalog name (`format_corner_label`, from the verified
  `analysis.json` selected layout) with its distance range, or on an
  uncalibrated layout `Sector N, a–b m` only. Region distance ranges read in
  whole metres (`1825–2100 m`); the bundle's values are not changed. Each region discloses its trace
  evidence (minimum speed, mean throttle/brake, the analysis's descriptive
  labels). A lap with no regions says so plainly.
- **Deeper evidence** (collapsed, below the report): braking-event counts
  (reference, compared, matched, unmatched) and matched-event values and
  differences; lap consistency (`consistency.json`: lap and sector count,
  median, MAD, fastest, slowest; corner time and event distributions).
  Missing values read "Not available because …" with the analysis's reason;
  fewer than three eligible laps gives no consistency summary and says why.
  The page makes no causal claims and gives no setup advice.

"Show on charts" links target the frame by name with the fragment
`#comparison=<lap>&region=<index>` (`index` is the region's position in
`loss_regions`, as in the report). The report reads that fragment on load and
on `hashchange`, switches comparison, zooms to the same range as its own region
buttons, clears the fragment so the link can be used again, then scrolls the
report to its charts. The fragment is cleared with `history.replaceState`
(no scroll, no `hashchange`, no history entry); if the sandboxed document
refuses that, it falls back to `location.replace("#")`. Clearing happens
before the scroll because an empty fragment scrolls to the top (Fix 14A:
links previously landed at the top of the report).
`workspace.js` replaces only the frame's URL fragment (no reload, no history
entry); without it the plain link still works. From 1200px the charts sit beside
the list, so focus stays on the link. On narrower, stacked layouts the page
scrolls to the charts and focus moves to the frame.
Each compared lap also has a **strip**: its length drawn to scale with one
numbered block per loss region, positioned by the stored distances and scaled
to the largest loss in the result. It is hidden from assistive technology and
the tab order because the ranked list carries the same information. There is no
strip when the track length is unknown.
This is a one-way URL fragment, not a message channel. The page's only action
on the frame is that navigation (`contentWindow.location.replace`, which
browsers allow across origins); it never reads or scripts the frame's document,
and the frame cannot reach the page. Reports generated before this feature
carry no `f1-report-navigation` marker; their workspace lists regions without
links and points to the report's own Loss regions list. Re-running the same
analysis does not add links: the app reuses the existing verified result (same
bundle ID), so links appear only on results created after this update, such as
a different lap selection.

## Isolation

The frame is `sandbox="allow-scripts allow-downloads"` (no
`allow-same-origin`), loads `/artifacts/<bundle-id>/report.html?embed=1` and
receives the existing artifact CSP (`sandbox allow-scripts allow-downloads;
default-src 'none'; connect-src 'none'; …`). `?embed=1` is the view URL: it is
served inline (no `Content-Disposition`) to the frame and when the same URL is
opened on its own — Cmd-click on a chart link, a new tab or a typed URL — as
long as any fetch metadata says same-origin or user-initiated (`Sec-Fetch-Site`
`same-origin`/`none`, `Sec-Fetch-Dest` `iframe`/`document`, or no metadata).
The CSP sandbox applies there too, so a top-level report is equally an opaque
origin. Requests without `embed=1` (the Download link has none), cross-site or
same-site requests and every other artifact stay attachments. The report therefore runs in an
opaque origin, cannot read the app page, cookies or the mutation token (the
workspace page carries no token) and cannot make network requests; app
mutations additionally require same-origin `Origin` and the CSRF token. The
workspace page itself uses the app CSP plus `frame-src 'self'`.

## Reuse

Charts, track map, shared cursor, zoom and reset, comparison switching and
loss-region navigation are the report's own; the workspace adds no chart or
analysis code. Task 8 adds only the fragment reader to `report.js` and the
navigation marker `<meta>` to `html_report.py`, so newly generated
`report.html` bytes differ from earlier ones; analysis values do not. Fix 14A
changes the fragment reader again (scroll after clearing), so `report.html`
bytes change once more for newly generated reports only; existing verified
reports keep their bytes and earlier behaviour. `REPORT_VERSION` is not bumped,
as in Task 8. The
report scrolls inside its frame, which fills most of the viewport; the page
has no horizontal overflow at 1440×900, 1280×800 or 390×844. Keyboard users
Tab from the controls into the frame and use the report's keys (arrow keys,
Home/End, Escape).
