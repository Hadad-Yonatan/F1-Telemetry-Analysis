# Architecture

F1 Telemetry Analysis is one local Python process (Flask on loopback) around a
deterministic analysis engine. The browser only shows values the backend has
computed. All code lives in `src/f1_telemetry/`; contracts are in `docs/`.

```
 Xbox / F1 25 ──UDP──▶ RecordingRuntime ──▶ data/captures/*.f1cap   (raw, lossless)
                         │                         │
 browser ◀─HTTP loopback─┤  /api/app/v1 (mutations: Origin + CSRF)  │
   Record · Sessions     │                         ▼
   Analysis · Settings   ├── CaptureInventory ── verify (read-only inspection)
   Demo · Workspace      ├── CaptureAnalysis ─── spawned child: analyze_capture
                         │                         │  staging → bundle → verify
                         │                         ▼
                         │              data/analysis/<bundle id>/  (immutable bundles)
                         │                         │ import
                         ├── LibraryService ◀── data/library/telemetry.sqlite3 (rebuildable index)
                         └── DemoJobs ─────── data/demo/{captures,analysis,library}  (separate)
```

## Capture and recording

- `capture_format.py` defines **F1CAPv1**: every UDP payload unchanged, with a
  receive timestamp and sender, CRC-framed ([docs/capture-format-v1.md](docs/capture-format-v1.md)).
- `capture.py` is the recorder: a 15-second preflight that buffers and keeps
  every preflight packet, a payload cap checked before the file is created, and
  a stop event with a short socket timeout. A file counts as saved only after it
  is closed and fsynced.
- `probe.py` (connection check) and `replay.py` (verify or resend a capture) are
  the matching command-line tools.

## App runtime, lease and jobs

- `local_app.py` builds the Flask app and the `f1-telemetry-app` entry point.
  `library_web.py` supplies the read-only pages, the loopback `Host` check,
  security headers and the artifact route. All mutations live under
  `/api/app/v1/` and require the same `Origin` plus a per-instance CSRF token;
  the read-only `/api/v1/` stays separate. Bodies are exact JSON field sets: no
  path, shell, file or upload input comes from HTTP.
- `app_runtime.py` (`RecordingRuntime`) owns the app state database
  `data/app/app.sqlite3` (random capture and job IDs, names, archive flags,
  job snapshots), the singleton `server.lock`, and the app-wide operation lease
  `data/app/operation.lock` (`FileLease`, non-blocking). Exactly one expensive
  operation runs at a time: probe, recording, verification, analysis, index
  rebuild or demo build/reset. A second request gets **409**; a repeated client
  request ID returns the same operation; refreshing never cancels; status
  reports a truthful stage and elapsed time. `start_background` runs
  non-recording work on a thread holding the lease, and `begin_finishing` is the
  single point after which a cancel gets **409 Finishing**. On restart,
  interrupted jobs are marked interrupted and nothing is rerun automatically.
- `status.js` polls `/api/app/v1/status` so every page shows the recording
  state.

## Inventory

`capture_inventory.py` enumerates managed captures and inspects them read-only
(framing, CRC, SHA-256, bounded session metadata, Time Trial support).
`app_inventory.py` (`CaptureInventory`) keeps the registry in the app database,
runs verification as a background job, and handles display names and archiving
(names never rename files). Sessions uses it through `inventory.js`.

## Analysis child

`app_analysis.py` (`CaptureAnalysis`) analyses one verified Time Trial recording
in a spawned child (`python -m f1_telemetry.app_analysis`). The child takes the
same operation lease (inherited descriptor), writes only into a job-owned
staging folder under `data/app/analysis-jobs/`, and exits when a parent-liveness
pipe reaches EOF. The parent alone decides between cancel and publication:
it verifies the staged bundle, renames it into `data/analysis/<bundle id>/`,
then imports it into the index; a crash between rename and import is reconciled
once on restart. Lap choice (`/analysis/<capture id>`, `laps.js`) reruns the
engine with a chosen reference and comparison laps; each choice is its own
immutable result.

The engine is `lap_analysis.analyze_capture` with its helpers (`decode`,
`normalize`, `session_policy`, `session_context`, `corner_catalog`,
`motion_analysis`, `driving_events`, `consistency`). Core schema 1 and algorithm
1.1.0 are fixed; `validation.py` locks results on real captures.

## Library and bundles

`analysis_output.py` writes a bundle: `analysis.json`, CSV traces, SVGs,
`report.md`, a self-contained `report.html` (`html_report.py`) and a
`bundle.json` manifest of sizes and SHA-256s. `bundle.py` verifies it; the
bundle ID is the SHA-256 of `analysis.json`. `library.py` keeps the rebuildable
SQLite index (`data/library/telemetry.sqlite3`); `library_service.py` reads it
read-only. Artifacts are served only after their size and hash match the index.

## Cache

`analysis_cache.py` is an opt-in, verified, disposable cache of prepared
analysis intermediates (`data/cache` by default, `--cache-dir` on the command
line). Results are byte-identical with or without it. The browser app's
analysis worker always passes an explicit cache for the fixed `data/cache`
folder (`--cache-dir`, set by the parent, never from HTTP) and records
`cache: hit|miss|off` in the job for information only. A hit is used only
after the whole capture is re-hashed; any cache fault means recompute, and if
the cache cannot even be opened the worker analyses without it. A verified hit
refreshes the entry's modification time, so pruning (32 entries) evicts the
least recently used. Settings shows the entry count and size, and *Clear
derived cache* runs a `clear_cache` job under the operation lease that deletes
only the cache's own entry files and refuses a symlinked folder
([docs/analysis-cache-v1.md](docs/analysis-cache-v1.md),
[docs/local-settings-v1.md](docs/local-settings-v1.md)).

## Workspace and report sandbox

`/workspace/<bundle id>` shows identity, official lap and sector differences
and plain-language findings (`app_workspace.py`, values read from the index)
outside an iframe that embeds the verified `report.html`. The report is served
with a sandbox CSP (`allow-scripts allow-downloads`, no network, unique origin)
and renders inline only when framed same-origin; otherwise it downloads. The
app page can only change the frame's URL fragment (*Show on charts*); the
report cannot reach the app or its mutations.

## Settings

`app_settings.py` and `settings.js`: the UDP port (saved atomically to
`data/app/settings.json`, applied to the next operation), Xbox connection help,
a storage summary and a verified index rebuild (a background job under the
lease) ([docs/local-settings-v1.md](docs/local-settings-v1.md)).

## Launcher

`Start F1 Telemetry.command` / `Stop F1 Telemetry.command` call
`app_launcher.py`. It recognises its own app through `data/app/server.json`
(mode 0600: URL, port, PID, per-run instance ID and CSRF token) checked against
`/api/app/v1/instance`, reuses a running app, starts one in the background with
a log, and stops it through `/api/app/v1/shutdown` (refused while an operation
runs). Its HTTP requests bypass any configured proxy
([docs/launcher-v1.md](docs/launcher-v1.md)).

## Synthetic demo

`demo.py` generates a deterministic synthetic Time Trial on a fictional circuit
(F1CAPv1, real packet layouts) and runs it through the production pipeline:
inspection, `analyze_capture`, bundle write and verification, then import into
a **separate** index. Everything lives under `data/demo/`
(`captures/`, `analysis/`, `library/telemetry.sqlite3`); the real recordings,
results, index and cache are never read or written. `DemoJobs` runs the build
and the reset as background jobs (`demo`, `demo-reset`) under the same lease,
guards, duplicate-request and cancel/finishing rules
([docs/offline-demo-v1.md](docs/offline-demo-v1.md)).

`local_app.register_demo` adds the browser side: `/demo` (`demo.js`: open,
progress, cancel, choose laps, reset), `/demo/workspace` (the normal workspace
template reading only the demo index), `/demo/artifacts/<bundle id>/<name>` (the
same sandbox and download rules), `GET`/`POST /api/app/v1/demo` and
`POST /api/app/v1/demo/reset`. The demo index always holds exactly one result;
choosing laps replaces it. Every demo page shows the banner "Synthetic demo —
not real telemetry" and names the circuit "Synthetic demo circuit (fictional)".

## Data layout

```
data/
  captures/            raw F1CAPv1 recordings (never modified by analysis)
  analysis/<id>/       immutable analysis bundles
  library/             rebuildable SQLite index of bundles
  app/                 app.sqlite3, operation.lock, server.lock, server.json,
                       settings.json, analysis-jobs/ (staging)
  cache/               derived analysis cache (app and command line; safe to clear)
  demo/                synthetic demo only: captures/, analysis/, library/
```

Nothing under `data/` is committed.

## Tests

`tests/` (unittest) covers the engine, formats, runtime, routes and guards;
`browser_tests/` drives real Chromium through every page, including the demo
journey, checking for console errors and external requests. CI runs the unit
tests on Python 3.11 and 3.14 and the browser tests on Python 3.14.
