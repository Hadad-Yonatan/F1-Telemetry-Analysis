# F1 Telemetry Analysis

A local Mac app for F1 25 **Time Trial** telemetry. It records the game's UDP
telemetry from an Xbox (or any device on the same network) without discarding a
single packet, then compares your laps against a reference lap and shows where
time was lost, with synchronized charts, a track map and plain-language
findings. Everything runs on your Mac: no account, no cloud service, no network
access beyond the local UDP stream.

![The telemetry workspace showing the synthetic demo](docs/images/workspace.png)

*All screenshots show the built-in synthetic demo, not real telemetry.*

## Requirements

- macOS (the double-click launcher is a macOS `.command` file; the app itself is
  plain Python and also runs from Terminal).
- Python 3.11 or newer.
- For recording: F1 25 with UDP telemetry enabled, on the same local network as
  the Mac. Not needed for the demo.

## Set up once

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[library]'
```

This installs the two runtime dependencies (`f1-packets` and Flask). Nothing
else is downloaded at run time.

## Launch

- **Double-click** **Start F1 Telemetry.command** in the repository root. It
  starts the app (or reuses the one already running) and opens your default
  browser. **Stop F1 Telemetry.command** quits it. The launcher never installs
  anything; see [the launcher notes](docs/launcher-v1.md) for port conflicts,
  logs and stopping.
- **From Terminal:** `.venv/bin/f1-telemetry-app`, then open
  [http://127.0.0.1:8765](http://127.0.0.1:8765). Options: `--port`,
  `--data-dir` (default `data`) and `--udp-port`.

The app binds HTTP to loopback only. Recordings, results and the app's own
small database live under `data/`, which Git ignores.

## Workflow

1. **Connect.** On **Record**, choose *Check connection*. In F1 25 set UDP
   Telemetry on, the UDP IP address to this Mac's LAN address and the port shown
   in the app (20777 by default; change it in **Settings**). The check listens
   for 15 seconds at most and saves nothing.
2. **Record.** Start recording, drive your Time Trial laps, then *Stop*.
   Refreshing or closing the page never stops a recording.
3. **Browse.** **Sessions** lists every recording. Rename or archive them
   (renaming never touches the file), and verify a recording before analysis.
4. **Analyse.** Choose *Analyse*: the fastest valid lap becomes the reference and
   every other valid lap is compared with it. Stages and elapsed time are shown;
   you can cancel until the result starts saving.
5. **Choose laps.** On **Analysis**, open a recording to pick any valid lap as
   the reference and which laps to compare. Excluded laps say why (invalid,
   unfinished, incomplete telemetry). Each choice becomes its own saved result.
6. **Inspect.** The telemetry workspace shows the official lap and sector
   differences, *Where time was lost* with *Show on charts* links, the full
   interactive report (speed, delta, throttle, brake, steering, gear and the
   track map, all synchronized) and deeper evidence such as braking events and
   lap consistency. *Download offline report* saves a self-contained HTML file.
7. **Settings.** UDP port, Xbox connection help, storage summary and a verified
   rebuild of the session index ([details](docs/local-settings-v1.md)).

Only one expensive operation (recording, verification, analysis, index rebuild
or demo build) runs at a time; anything else waits and says so.

| Record | Sessions |
|---|---|
| ![Record page](docs/images/record.png) | ![Sessions page](docs/images/sessions.png) |

## Try the demo (no Xbox needed)

Open **Sessions** (or **Analysis**) and choose **Open demo**. The app generates
a short Time Trial on a fictional circuit, checks it and analyses it with the
same engine as a real recording, in about a second, with no network. The demo
has five timed laps with a few deliberate mistakes: lap 3 is the fastest, lap 4
is marked invalid for track limits and lap 6 is unfinished. From the demo page
you can open the workspace, choose a different reference and comparison laps,
and *Reset demo* to remove it.

Every demo page carries the banner **Synthetic demo — not real telemetry**. The
demo is stored separately under `data/demo/` with its own index; your
recordings, results and settings are never read or changed by it. Inside the
embedded report the fictional circuit appears as "Track 99", an ID no real
circuit uses. A three-minute walkthrough is in
[docs/demo-script.md](docs/demo-script.md); the engine is described in
[docs/offline-demo-v1.md](docs/offline-demo-v1.md). Command-line equivalent:
`python -m f1_telemetry.demo build|reset --data-dir data`.

| Demo page | Findings |
|---|---|
| ![Synthetic demo page with lap choice](docs/images/demo.png) | ![Where time was lost, synthetic demo](docs/images/findings.png) |

| Show on charts (inside the report) | Narrow screen |
|---|---|
| ![Report zoomed to a loss region, synthetic demo](docs/images/report.png) | ![Workspace at 390 px wide, synthetic demo](docs/images/workspace-mobile.png) |

## Limits

- **Time Trial only**, one session per recording. Practice, qualifying and race
  modes stay outside the app; a recording containing several sessions is
  reported as unsupported, never silently partial.
- **Corner names only on calibrated layouts** (the circuits listed under
  *Compare valid laps*). Everywhere else loss regions are labelled by sector and
  metre range; metre labels are lap distance, not calibrated positions.
- **No setup advice.** Findings describe what the telemetry shows, not why, and
  never recommend setup changes.
- **Validation status:** automated browser tests run in Chromium. Safari has not
  been tested automatically, and the full browser recording path has not yet been
  verified with a real Xbox; the analysis engine itself is validated on real
  captures (see *Validate across circuits*).
- No installer, app bundle, auto-update, release packaging or hosting.
- Architecture overview: [ARCHITECTURE.md](ARCHITECTURE.md).

## Credits

- Packet layouts from [`f1-packets`](https://pypi.org/project/f1-packets/); web
  app built with [Flask](https://flask.palletsprojects.com/).
- Fonts bundled under the SIL Open Font License: Atkinson Hyperlegible
  (Braille Institute of America) and Barlow Condensed (The Barlow Project
  Authors); the licence texts ship next to the font files.
- F1 and F1 25 are trademarks of their owners. This is an independent hobby
  project, not affiliated with or endorsed by Formula 1, EA or Codemasters.
  Telemetry is the game's own UDP output.

# Command-line tools

The app is built on these tools, which also work on their own.

## UDP connectivity probe

The first milestone is to verify that the Xbox telemetry stream reaches this
Mac. Close any other telemetry receiver first, then run:

```bash
source .venv/bin/activate
PYTHONPATH=src python -m f1_telemetry.probe
```

The car must already be on track. The probe waits for up to 15 seconds and
exits successfully as soon as exact F1 25 `Lap Data` and `Car Telemetry`
packets arrive; `Motion` is also preferred. It prints progress while no packets
arrive and reports a configuration checklist on failure. Use `--timeout 0` to
restore continuous listening until Control+C. The probe only counts headers
and does not save packet data.

If no data arrives, verify that UDP Telemetry is enabled in F1 25, the game's
UDP IP Address is the Mac's current LAN IPv4 address, both devices are on the
same non-guest network, the UDP port is `20777`, macOS firewall or VPN software
allows the traffic, and no other telemetry receiver is using that port.

## Lossless capture

Record a short session to a timestamped file under `data/captures`:

```bash
source .venv/bin/activate
PYTHONPATH=src python -m f1_telemetry.capture
```

The recorder runs the same 15-second connection test before creating the
output file. It buffers and then writes every preflight datagram after the test
passes, so the check does not discard received packets. A failed or interrupted
test leaves no capture file. Use `--connection-timeout 0` to disable the guard.
Stop a successful recording safely with Control+C. A specific new output path
can be supplied as the first argument. Existing captures are never overwritten.
The versioned F1CAP format stores timestamps and sender metadata alongside each
unchanged UDP payload; its binary layout is documented in
[`docs/capture-format-v1.md`](docs/capture-format-v1.md).

Verify a capture and inspect its packet counts offline:

```bash
PYTHONPATH=src python -m f1_telemetry.replay data/captures/example.f1cap
```

To send the original payloads to another local UDP listener, add
`--destination 127.0.0.1:20778`. Add `--realtime` to preserve the original
timing, or omit it to replay as quickly as possible.

## Normalize player telemetry

Validate and join Lap Data with Car Telemetry using session and frame identity:

```bash
PYTHONPATH=src python -m f1_telemetry.normalize data/captures/example.f1cap
```

Add `--output data/normalized/example.csv` to create a CSV. The columns and
their units are defined in
[`docs/normalized-sample-v1.md`](docs/normalized-sample-v1.md). Generated CSV
and capture files under `data/` are ignored by Git.

## Compare valid laps

Validate official lap history, discard incomplete and invalid laps, reconstruct
the final attempt after lap restarts, and compare every valid lap with the
fastest valid lap:

```bash
PYTHONPATH=src python -m f1_telemetry.lap_analysis data/captures/example.f1cap
```

The analyzer resamples traces on a one-metre distance grid, verifies the final
delta against the official lap-time difference, and ranks continuous time-loss
regions. The rules and thresholds are documented in
[`docs/lap-analysis-v1.md`](docs/lap-analysis-v1.md).

Create a reproducible analysis bundle in a new directory:

```bash
PYTHONPATH=src python -m f1_telemetry.lap_analysis \
  data/captures/example.f1cap --output-dir data/analysis/example
```

The bundle contains canonical session and comparison metadata in
`analysis.json`, a complete distance-aligned CSV trace for each comparison,
a matching six-panel SVG, a deterministic `report.md`, and a self-contained
interactive `report.html`. Open the HTML file directly from disk; its fonts,
styles, scripts, and rounded trace data are embedded and it makes no network
requests. Six synchronized panels support comparison selection, cursor
inspection, channel visibility, region navigation, and distance zoom. Both
reports cover every loss region, including aggregate trace evidence, matched
driving-event measurements, and explicit unmatched events.
Analysis also records [session and lap context](docs/session-context-v1.md),
including observed weather, assists, setup fingerprints, and changes during
eligible laps. Missing context is explicit and does not change lap eligibility.
The `bundle.json` manifest records each artifact's size and SHA-256. The
bundle ID is the SHA-256 of the exact `analysis.json` bytes.
Existing output directories are never overwritten. Use `--reference-lap` to
replace the default fastest eligible reference and repeat `--comparison-lap`
to select specific eligible laps.

The analyzer uses the bundled, versioned F1 25 corner catalog for Albert Park,
Shanghai, Sakhir, Catalunya, Monaco, Montréal, Silverstone, Hungaroring, Spa,
Monza, Marina Bay, and Suzuka.
Matching regions are labeled with official turn numbers and named complexes in
console, JSON, and Markdown output. Unknown tracks retain sector and
metre-range labels. Supply `--corner-catalog PATH` to replace the bundled
catalog for one run, or `--no-corner-catalog` to disable corner association.
A known track ID with a different Session-packet track length is rejected so a
catalog cannot silently label the wrong layout. The strict catalog contract
and calibration method are documented in
[`docs/lap-analysis-v1.md`](docs/lap-analysis-v1.md#corner-catalog).
Capture identities and official map/name sources are recorded in
[`docs/corner-catalog-sources.md`](docs/corner-catalog-sources.md).

Create a dependency-free SVG comparison against the fastest eligible lap:

```bash
PYTHONPATH=src python -m f1_telemetry.plot data/captures/example.f1cap \
  --comparison-lap 6 --output data/analysis/lap-comparison.svg
```

The plot contains aligned speed, delta, throttle, brake, steering, and gear
panels. Detected time-loss regions are shaded on the delta panel.

The analyzer includes [Motion and track maps](docs/motion-analysis-v1.md)
when matching packets are available. Use `--motion required` to require
usable coverage or `--motion off` for core analysis only.

## Index local analysis history

```bash
f1-telemetry-library init
f1-telemetry-library import data/analysis/example
f1-telemetry-library verify
```

The SQLite index lives at `data/library/telemetry.sqlite3` by default. Run
`f1-telemetry-library rebuild data/analysis` to replace it with a fresh index
of all bundles in that tree. The index references the original report paths
and never copies the capture or artifacts. See the
[library and bundle contract](docs/session-library-v1.md) for legacy bundles,
verification, and recovery.

Install the optional interface to browse that index:

```bash
python -m pip install '.[library]'
f1-telemetry-library serve
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765). The service is read-only
and only binds to loopback addresses.

Use [controlled setup experiments](docs/setup-experiments-v1.md) to compare
declared setup changes across eligible laps from verified Time Trial bundles.

## Browser app details

See the [local recording app contract](docs/local-recording-app-v1.md) for
startup options, interrupted-recording recovery and current boundaries, and the
[telemetry workspace notes](docs/telemetry-workspace-v1.md) for the workspace.
The app keeps recordings in `data/captures` and operation metadata in
`data/app/app.sqlite3`.

## Validate across circuits

The tracked cross-circuit manifest locks capture identity, session invariants,
lap selection, and per-capture quality gates. Run the suite entirely offline:

```bash
PYTHONPATH=src python -m f1_telemetry.validation run \
  validation/cross-circuit-v1.json \
  --capture-dir data/captures \
  --output-dir data/validation/cross-circuit-v1
```

The command atomically writes deterministic `validation.json` and
`validation.md` files. Exit status 0 means every check passed, 1 means analysis
completed but at least one invariant or quality gate failed, and 2 means an
input or capture-identity error prevented a valid run. Existing output
directories are never overwritten.

After recording a new circuit, print a candidate case for review:

```bash
PYTHONPATH=src python -m f1_telemetry.validation baseline \
  data/captures/monza-YYYYMMDD.f1cap --case-id monza-time-trial
```

Raw captures and generated validation directories remain local and ignored.
The manifest is the only validation artifact committed to the repository.

Run the automated tests with:

```bash
PYTHONPATH=src python -m unittest discover -s tests
```
