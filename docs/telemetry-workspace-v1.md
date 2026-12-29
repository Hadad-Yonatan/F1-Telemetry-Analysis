# Analysis page (telemetry workspace) v1

`/workspace/<bundle-id>` answers one question: where did this lap lose time? It
shows one compared lap at a time against the reference lap. "Open" in Sessions,
the Choose laps page and finished-analysis messages lead here. The library-only
server keeps `/reports/<bundle-id>` unchanged.

## What the page shows

- **Lap tabs**: each compared lap with its official difference to the reference.
  `?lap=N` picks one; without it the lap closest to the reference opens, as in the
  report. A lap outside the analysis is "not found".
- **Where you lost time**: the lap's `loss_regions`, largest `time_loss_s` first
  (ties in track order). Five are listed; the rest fold into "N smaller losses".
  Each has its place, its loss and at most two of the analysis's own
  observations. The place is the corner-catalog name (`format_corner_label`), or
  on an uncalibrated layout the distance range in whole metres. Opening a loss
  zooms the charts to it and shows up to three figures: brake point, minimum
  speed and full throttle from the matched braking event, otherwise the
  stretch's averages.
- **Sectors**: the lap's official sector differences.
- **Charts**: time lost, speed, throttle, brake and gear over lap distance, with
  one shared cursor. Drag to zoom, arrow keys to move, Escape for the full lap.
  The zoomed stretch is kept in the address (`#m=start-end`), so it survives
  switching laps and reloading.
- **Track map**: the reference line as seen from above, north up, with the losses
  or the zoomed stretch marked.
- **Change laps**, shown only when the result belongs to a verified recording in
  this app, and **More**: "All lap data" (every other value the analysis holds)
  and "Download report" (the verified `report.html`).

Missing values read "—", never zero. A recording without a track map or corner
names says so under the charts. The page makes no causal claims and gives no
setup advice.

## Where the numbers come from

`app_workspace.py` selects, orders and formats values the analysis already
produced. `GET /api/app/v1/workspace/<bundle-id>/traces?lap=N` (and
`/api/app/v1/demo/traces`) returns the traces embedded in the verified
`report.html`, unchanged. Every report version embeds them, so results saved
before this page existed draw the same charts. The browser only draws.

## Map direction

The game's z axis points south. Stored map points (`positions_m`) therefore run
to the driver's *left* on x and forward on y. The page turns them back using the
stored `forward_world_xz`; `track-map.svg` and the report draw them with the
start direction up. Before 2026-12-29 all three were mirrored left to right.
Stored positions have not changed. Report files saved earlier keep their bytes,
so their maps stay mirrored; the analysis page draws those results correctly.

## Isolation

The analysis page carries no mutation token, embeds no frame and uses the app
CSP. The report still runs sandboxed at `/reports/<bundle-id>`: the frame is
`sandbox="allow-scripts allow-downloads"` (no `allow-same-origin`), loads
`/artifacts/<bundle-id>/report.html?embed=1` and receives the artifact CSP
(`sandbox allow-scripts allow-downloads; default-src 'none'; connect-src
'none'; …`). `?embed=1` is served inline as long as any fetch metadata says
same-origin or user-initiated; other requests are attachments. The report runs
in an opaque origin, cannot read the app, its cookies or its token, and cannot
make network requests.

Reports accept the fragment `#comparison=<lap>&region=<index>`, which opens that
loss region on their own charts.
