# Offline demo engine

`f1_telemetry.demo` makes a synthetic Time Trial session locally and runs it
through the same pipeline as a real recording. Anyone can then try the app
with no Xbox, no game and no network. The data is generated. It is not real
telemetry, and it says nothing about real driving, cars, drivers or circuits.

The engine is described first; [In the app](#in-the-app) covers the Open Demo
page, its routes and the demo workspace. A short walkthrough is in
[demo-script.md](demo-script.md).

## What is generated

`write_demo_capture(path, *, seed=DEFAULT_SEED)` creates a new F1CAPv1 file
with the production `CaptureWriter`. Each record is a normal F1 25 UDP packet
(packet format 2025) built from the `f1-packets` layouts the game sends. No
second format is involved. The file is created exclusively and is never
overwritten.

- **Circuit:** a fictional, closed 2,329 m loop with six corners, from a 22 m
  hairpin to a 140 m-radius fast right. The two free straights are solved so
  that the loop closes exactly. The Session packet uses track ID 99, which no
  real circuit uses. The corner catalog therefore reports `track_not_found`
  and no corner names are claimed. The Session type is 18 (Time Trial).
- **Driving model:** a simple point-mass lap model. Corner speed depends on
  radius, with grip growing with speed. Braking and acceleration limits depend
  on speed. A backward pass sets the braking zones and a forward pass sets
  acceleration. Throttle, brake, steering, gear, RPM, world position, velocity,
  heading and g-forces are all derived from that model.
- **Laps:** a 3 s run-up from before the line (out-lap status), then five timed
  laps, then the first 2.5 s of an unfinished lap 6. All packets are sent at
  20 Hz.

  | Lap | Status | Purpose |
  |---|---|---|
  | 1 | Valid | Brakes early for Turn 1 and is slower through Turn 3 |
  | 2 | Valid | Slow through Turn 4 and late on the throttle out of Turn 6 |
  | 3 | Valid, fastest | The reference lap |
  | 4 | Officially invalid | Cuts Turn 4: quicker, but invalid (track limits) |
  | 5 | Valid | Late on the throttle out of Turns 2 and 5, early braking for Turn 4 |
  | 6 | Incomplete | Shows the "not a complete lap" exclusion |

  Outside its listed mistakes, a lap differs from lap 3 by at most 0.2 percent
  per corner (seed-dependent jitter) plus a small lateral line offset. Each
  comparison therefore has a few clear loss regions and matched braking events,
  rather than one region covering the whole lap. Four eligible laps give the
  consistency analysis enough laps.
- **Packets:** Motion (0), Session (1), Lap Data (2), Car Telemetry (6),
  Session History (11) and Motion Ex (13). Participants, Event and Car Setup
  packets are never written, so no driver, team or setup data exists.
- **Size and speed:** about 21.7 MB and just under 20,000 records
  (19,932 with the default seed; the count varies slightly by seed). Generating the file
  takes under 0.1 s and the full build takes about 0.6 s on an Apple-silicon
  Mac.

### Labels

Every label a person can see says that the data is synthetic demo data:

- the capture basename `synthetic-demo-time-trial.f1cap`, which appears in
  `analysis.json`, the session index and the report title;
- `DEMO_LABEL`: "Synthetic demo session — generated data, not real telemetry";
- `DEMO_TRACK_LABEL`: "Synthetic demo circuit (fictional)";
- `DEMO_DRIVER_LABEL`.

The sender address is `192.0.2.25`, an RFC 5737 documentation address. The
session UID is `0x5DE0…` combined with the seed.

## Determinism

The same seed always produces a byte-identical capture. The creation time and
every per-record timestamp are fixed constants derived from the frame clock.
All variation comes from `random.Random(seed)`. Analysis is deterministic, so
`analysis.json` and the bundle ID are identical across runs and across data
roots. Seeds are integers from 0 to 2^32 - 1, and the default is 2025.

Byte identity is guaranteed on one platform and Python build. The generator
uses `math.sin`/`cos`, so another C library could in principle change a float
in its last bit. For that reason the tests compare two runs on the same machine
and do not pin a hash.

## Managed demo roots

`demo_roots(data_root)` returns fixed locations under the app data root. The
user's `captures/`, `analysis/`, `library/` and app database are never read or
written:

```
<data root>/demo/captures/synthetic-demo-time-trial.f1cap
<data root>/demo/analysis/<bundle id>/
<data root>/demo/library/telemetry.sqlite3
<data root>/demo/.staging-<random>/     (only while a build runs)
```

The data root and every demo directory must be real directories with no
symbolic links. Anything else is refused with an `AppError`. Directories are
created with mode 0700.

## Pipeline and API

`build_demo(data_root, *, seed, lease=None, stop=None, on_stage=None,
begin_publishing=None) -> DemoResult` runs these steps:

1. Takes the app-wide operation lease `<data root>/app/operation.lock`, which
   is the same `FileLease` that recording, verification, analysis and index
   rebuild use. If that lease is busy, it raises `DemoError` with status 409
   and changes nothing. A caller that already holds the lease passes it as
   `lease`, and it must be this root's lock.
2. Writes the capture into a private staging directory.
3. Verifies it with `capture_inventory.inspect_capture`. It must come back
   `verified` with `time_trial` support.
4. Runs `analyze_capture(..., motion="auto", session_policy="time-trial")`,
   then `write_analysis_bundle` and `verify_bundle`. These are the same engine
   defaults as browser analysis.
5. Publishes. The capture is replaced only if its bytes differ. The bundle is
   renamed to `analysis/<bundle id>`, or reused if an identical, verifying copy
   is already there. A damaged demo copy is regenerated. Other bundles and any
   index entries not belonging to the current demo are removed (a demo index
   that is not a readable database is deleted with its `-wal`, `-shm` and
   `-journal` files and rebuilt), so the demo
   index always holds exactly one result. When anything is stale, the old index
   and its `-wal`, `-shm` and `-journal` files are removed **before** the old
   result folders, so a reader sees "no demo" rather than a link to a removed
   result. Then `import_bundles` runs.

Stages are reported through `on_stage`. A `stop` event checked between stages
cancels with `DemoError("Cancelled. The demo was not changed.")` and leaves
nothing behind. `begin_publishing` is the single point after which
cancellation is refused. Returning False from it cancels the build. Running the
build again with the same seed reuses everything and imports nothing.

`reset_demo(data_root, *, lease=None) -> bool` takes the same lease and removes
only `<data root>/demo`. It refuses a symlinked demo folder.

`DemoJobs(runtime)` is the thin adapter the app routes use. `start(request_id,
selection=None)`
and `reset(request_id)` run through `RecordingRuntime.start_background(...,
with_lease=True)` as the job kinds `demo` and `demo-reset`. They therefore get
the app's existing behaviour: 409 when busy or recovering, the same operation
for a repeated request ID, refresh never cancels, and truthful stage and
elapsed time from `runtime.status(job_id)`. Publication uses
`runtime.begin_finishing`, so a cancel after that point gets the app's 409
"Finishing" response. The finished job's `outcome` holds the bundle ID, the
reference lap, the comparison laps, the eligible laps, the seed and the label.
No path, file or seed comes from HTTP. A demo job interrupted by a crash is
marked interrupted on restart like any other job. Running it again repairs the
demo, because the build is idempotent.

The build runs in-process in the background thread and does not use a spawned
child. It takes well under a second, and `stop` is honoured between stages.

`python -m f1_telemetry.demo build|reset [--data-dir DIR] [--seed N]` is a
small command-line wrapper over the same functions. No console script was added.

## In the app

**Open demo** on Sessions and Analysis leads to `/demo`, the demo page. All of
it goes through the app's existing `/api/app/v1` guards (loopback `Host`, same
`Origin`, per-instance CSRF token, exact JSON fields):

| Route | Purpose |
|---|---|
| `GET /demo` | Open, progress (stage + elapsed), cancel, choose laps, reset |
| `GET /api/app/v1/demo` | Current demo result and its laps (or `null`), the running job |
| `POST /api/app/v1/demo` `{request_id}` | Build the default demo (job kind `demo`) |
| `POST /api/app/v1/demo` `{request_id, reference_lap, comparison_laps}` | Rebuild with chosen laps |
| `POST /api/app/v1/demo/reset` `{request_id}` | Remove `<data root>/demo` (job kind `demo-reset`) |
| `GET /demo/workspace` | The normal telemetry workspace, reading only the demo index |
| `GET /demo/artifacts/<bundle id>/<name>` | Demo artifacts, same sandbox CSP and download rules |

Status and cancel use the existing `GET /api/app/v1/jobs/<id>` and
`POST /api/app/v1/jobs/<id>/stop`; after publication begins a cancel gets 409
"Finishing". Chosen laps are checked against the demo index with the same rules
as browser lap choice (eligible, no self-comparison, at least one compared lap)
and passed to `build_demo(reference_lap=..., comparison_laps=...)`; the engine
rejects anything else with 422. Choosing laps replaces the single demo result.
Choosing laps before the demo exists returns 409.

The read routes open the demo index read-only and only when `demo/` and
`demo/library/` are real directories and the index is a regular file; a
symlinked or damaged demo reads as "no demo" until Open demo rebuilds it.

Labels: every demo page carries the banner "Synthetic demo — not real
telemetry", the workspace is titled "Synthetic demo session" and names the
circuit "Synthetic demo circuit (fictional)" instead of "Track 99", and the
downloaded report is named `synthetic-demo-report.html`. The embedded report is
the unchanged production report, so inside it the track still reads "Track 99"
and the file `synthetic-demo-time-trial.f1cap`; the workspace says so next to
it. Sessions describes a running demo job as "Building the synthetic demo".
While a demo build or reset holds the lease, the header and Record say so: a
build can be cancelled in Sessions or on the Demo page; a reset can't be
cancelled. A refused recording or connection check says the same.

## What it is not

- It is not real telemetry, not a recording of the game, and not evidence
  about any real circuit, car, driver or team.
- It is not a validation fixture for the analysis mathematics. The locked
  real-capture validation is unchanged and still needed.
- It does not prove the Xbox recording path. Real Xbox capture remains
  separately unverified until it is tested.
- Nothing it generates (capture, bundles, index) is committed to the
  repository.
