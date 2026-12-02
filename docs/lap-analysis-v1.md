# Lap analysis methodology, version 1

## Eligibility

A lap is eligible only when both conditions hold:

1. Session History validity bits `0x01`, `0x02`, `0x04`, and `0x08` are all set.
2. Official lap time and all three sector times are non-zero, and the sector sum
   agrees with the official lap time within 5 milliseconds.

This excludes incomplete laps even when some validity bits are set, and it
excludes completed laps that the game marks invalid.

The local app shows each lap's eligibility with the engine's reason in plain
words and lets the user choose any eligible lap as the reference and a
non-empty set of other eligible laps to compare. The choice only selects the
`reference_lap` and `comparison_laps` passed to `analyze_capture`; it does not
change any method in this document, and each choice is a separate immutable
bundle.

## Restart reconstruction

In Time Trial, Restart Lap can keep the same lap number and continue increasing
both frame identifiers while resetting the lap timer. Consequently, grouping
only by lap number or deduplicating frame identifiers is insufficient.

For each officially eligible lap, the analyzer finds the last transition from
a zero lap timer to a positive timer within 100 metres of the timing line. All
earlier samples under that lap number are discarded as abandoned attempts. The
remaining samples must progress monotonically in distance and lap time and
reach within 10 metres of the official track length.

## Alignment and delta

Traces are linearly interpolated onto a common 1-metre lap-distance grid.
Continuous channels are interpolated; gear uses the nearest source sample. A
zero-distance time point and an official finish-time point at the Session
packet's track length anchor every lap.

The displayed delta is comparison elapsed time minus reference elapsed time.
A positive value means the comparison lap is behind. The final calculated
delta must match the official lap-time difference; any non-zero error is
reported.

## Time-loss regions

Delta changes are evaluated in 25-metre bins. A bin is considered a loss when
delta increases by at least 0.003 seconds. Adjacent loss bins are merged, and a
continuous region is reported when its total increase is at least 0.020
seconds. Regions are ranked by delta increase.

Evidence currently includes minimum speed and mean throttle and brake within
the region. These are descriptive trace differences, not proof of causation.
Braking-point and throttle-application timing are supplied by the separate
fixed driving-event rules below.

Evidence labels use fixed numeric rules. A region is labeled for lower minimum
speed when the comparison is more than 2 km/h lower, for lower average
throttle when it is more than 0.05 lower, and for higher average brake when it
is more than 0.05 higher. A region that crosses none of those thresholds is
labeled as a mixed trace difference.

## Driving events

Algorithm version 1.1 adds deterministic braking and corner-exit evidence.
Braking starts after brake input remains at or above 0.05 for 3 metres and ends
after it remains at or below 0.02 for 5 metres. Interruptions of at most 5
metres are merged. Events shorter than 10 metres or with peak brake below 0.20
are rejected.

For every accepted event, minimum speed is searched from brake onset until the
earlier of the next braking event or 250 metres after brake release. Throttle
reapplication is the first 10 continuous metres at or above 0.80 after minimum
speed. Coasting is measured between brake release and throttle reapplication
where throttle is at most 0.05, brake at most 0.02, and speed at least 80 km/h;
coast spans shorter than 10 metres are ignored.

Reference and comparison events are paired by the nearest unmatched
minimum-speed location within 150 metres. Loss regions use the paired event
with the greatest window overlap, with the window extended 100 metres after
throttle reapplication. A region can instead reference an unmatched event from
one lap; the analyzer records this explicitly rather than pairing unrelated
events.

Event labels require at least 5 metres of braking-point difference, 10 metres
of braking-distance difference, 10 metres of coasting difference, 5 metres of
throttle-reapplication difference, or 2 km/h of minimum-speed difference.

## Corner catalog

The bundled `corner-catalog-v1.json` is a strict, immutable F1 25 catalog for
Albert Park, Shanghai, Sakhir, Catalunya, Monaco, Montréal, Silverstone,
Hungaroring, Spa-Francorchamps, Monza, Marina Bay, and Suzuka. Its root records
catalog schema version 1, catalog ID `f1-25-corners-v3`, packet format 2025,
game year 25, and ordered
track definitions. The exact bundled bytes currently have SHA-256
`76a5eeb9f27030ac1ab71256093a67683851056fc3f62a242a506f31a65a9eaa`.
Every saved analysis also records this digest, the selection status, and the
complete selected track definition so a result never depends on a later
installed catalog.

Each track definition contains its exact in-game track ID and Session-packet
length. Each ordered turn contains a stable lowercase ASCII ID, official turn
number, display name, left/right direction, and entry, apex, and exit distance.
Optional complexes contain ordered consecutive turn IDs. Catalog documents
reject unknown or missing fields, duplicate identifiers or turn numbers,
non-finite values, overlapping turn windows, invalid complex membership, and
the wrong packet format or game year.

Selection uses the exact track ID. A missing track continues without corner
labels. A matching ID whose catalog length differs from the Session packet is
fatal because it may represent a different layout. `--corner-catalog PATH`
completely replaces the bundled catalog for one run; `--no-corner-catalog`
records an explicit disabled selection.

A loss region overlaps a turn only when their shared distance is greater than
zero. All overlaps are recorded in catalog order. The primary turn has the
greatest overlap, with earlier entry distance and then stable turn ID resolving
ties. Every complex containing an overlapping turn is recorded. When a region
spans two or more turns in one complex, reports use the complex name and turn
range; otherwise they use the primary turn number and name. Regions with no
overlap retain the existing sector and metre-range description.

### Calibration methodology

The bundled definitions were calibrated against locked dry Time Trial
captures. All eligible laps
were resampled at one metre. A local review trace used the per-metre median of
steering, speed, braking ranges, minimum-speed locations, and sustained
throttle reapplication. Only the calibration steering trace was smoothed, with
an 11-metre centered mean; analysis inputs and formulas were not changed.

Official turn order, numbering, direction, and names were reviewed against the
[Formula 1 Spa corner guide](https://www.formula1.com/en/latest/article/explained-how-every-corner-at-the-circuit-de-spa-francorchamps-got-its-name.1o6cyXf5F6q9VFFcgMqTqs.1o6cyXf5F6q9VFFcgMqTqs),
[Monza circuit guide](https://www.monzanet.it/en/circuit/),
[FIA 2025 Monaco circuit map](https://www.fia.com/system/files/decision-document/2025_monaco_event_-_circuit_map_-_monaco_2025_revised.pdf),
and [Formula 1 Monaco corner guide](https://www.formula1.com/en/latest/article/explained-how-every-monaco-corner-got-its-name.5ClYqWmfpeUpsRJA6mDNaX.5ClYqWmfpeUpsRJA6mDNaX).
The FIA maps, official naming sources, capture identities, and
integrity evidence are recorded in
[`corner-catalog-sources.md`](corner-catalog-sources.md).
Apexes use reviewed direction-consistent steering peaks. Entry and exit use
sustained steering transitions around the apex, with at least five continuous
metres reviewed; adjacent chicane turns split at the steering direction change.
All eligible laps were checked to avoid fitting the definition to the selected
reference lap. Committed distances are rounded to three decimals, ordered,
non-overlapping, and bounded by the locked in-game lengths recorded in the
catalog and source ledger.

## Stable output bundle

With `--output-dir`, the analyzer creates a new directory containing:

- `analysis.json`, with capture identity, algorithm parameters, session and
  eligibility metadata, selected laps, sector deltas, finish verification,
  loss regions, driving events, matching state, numeric evidence, catalog
  identity, the selected track definition, per-region corner IDs, and the
  consistency artifact's path, versions, availability, and SHA-256;
- `consistency.json`, with the result for every eligible lap (see below);
- `motion.json` and `track-map.svg`, when [Motion analysis](motion-analysis-v1.md)
  is enabled, with shared-sample dynamics and the aligned reference map;
- `report.md`, with lap eligibility, every ranked loss region, sector and
  distance and corner context, factual event observations, and relative links
  to traces and plots;
- `report.html`, a self-contained interactive view of the same completed
  result with comparison selection, synchronized speed/delta/input/gear
  panels, cursor values, channel controls, and region-based zoom;
- one `lap-XX-vs-YY.csv` per comparison, containing the complete aligned time,
  delta, speed, throttle, brake, steering, and gear traces;
- one matching `lap-XX-vs-YY.svg` six-panel plot per comparison; and
- `bundle.json`, which records the exact SHA-256 and size of each artifact.

The complete bundle is written to a temporary sibling directory and renamed
into place only after every file succeeds. Existing destinations are rejected.
Distances are serialized to three decimal places, time and continuous
telemetry values to six decimal places, and integer fields remain integers.
JSON keys are sorted, non-finite numbers are rejected, and no execution time is
included, so repeated analysis of the same capture and configuration produces
byte-identical files.

The HTML renderer receives the same canonical analysis document written to
`analysis.json`; presentation code does not derive sectors, regions, events,
evidence, or telemetry deltas. CSS, JavaScript, the Atkinson Hyperlegible
regular and bold fonts, and the rounded traces are embedded in the file. A
restrictive content-security policy prevents connections and external
resources, so the report opens directly with a local-file URL. The bundled
font files are redistributed under the SIL Open Font License 1.1, included
with the package as `AtkinsonHyperlegible-OFL.txt`. The typeface is published
by the [Braille Institute](https://www.brailleinstitute.org/freefont/).

## Analysis cache

The `f1-telemetry-analyze` command reuses verified intermediates from
`data/cache` by default; `--cache-dir PATH` chooses another directory and
`--no-cache` turns it off (the two are mutually exclusive). The Python API
`analyze_capture(..., cache=None)` writes nothing unless an explicit
`AnalysisCache` is passed. The cache only changes speed: bundles are
byte-identical with and without it, and cache counters are reported on stderr
and on the cache object, never in artifacts. See
[analysis-cache-v1.md](analysis-cache-v1.md).

## Session policy

`--session-policy auto` uses the mode reported by F1 25's Session packet.
An explicit `--session-policy time-trial` requires Time Trial rather than
forcing those rules onto a different mode. Unknown modes and recognized
modes without an implemented policy fail with an explanation.

Time Trial remains the validated policy. Policy schema 1 and method
`1.0.0` are recorded separately from comparison algorithm `1.1.0`.
The refactor preserves official history eligibility, retained flying-lap
samples, fastest-eligible reference selection, and the existing numeric
comparison and validation gates.

Practice and Qualifying are available only with
`--allow-experimental-session-mode`. They are tested with synthetic packet
timelines; no real capture validation is claimed. They reject invalid or
incomplete timing, pit-entry, pit-exit, installation, and interrupted laps,
as well as laps with a known change to a cohort condition while timed.
Each recorded exclusion remains in the lap eligibility table.

Default comparisons use the fastest eligible lap that has a partner with
the same known condition cohort. The cohort includes lap-start weather and
temperatures, car and performance settings, assists, setup fingerprint,
tyre compounds and fitted set when known, and stable car controls.
Routine fuel burn and tyre age are recorded but do not split a cohort.
Missing required evidence cannot certify a match. To compare across
conditions or missing evidence, select both `--reference-lap` and
`--comparison-lap` and pass `--allow-cross-context`. The analysis records
the override, field-level differences, and any missing cohort fields.
Consistency remains a descriptive summary of all eligible laps.

Race uses the same experimental opt-in and comparison override. It also
requires matching Event, Car Damage, and pit evidence. Its policy excludes
laps with safety car, virtual safety car, formation, red flag, pit, tyre
transition, or observed damage change. Routine tyre and power-unit wear
are not changes to the damage state. Missing required race evidence is
not treated as a clean lap. Red-flag events and red-period counter
increases remain active until observed race resumption.
The exclusion window includes unpaired raw Lap Data at the lap boundaries,
and recorded safety-car counter increases count even if the Event was missed.

A recorded pit stop or tyre change starts a new stint on the next
non-transition lap. Default comparisons stay within both the same stint
and the same condition cohort. The report's `race_evidence` records the
observed stints, lap-start damage, pit counters, and race-specific
exclusion reasons. These rules are synthetic-tested and experimental,
not validated on a live Race capture.

## Lap consistency

Consistency schema 1, method `1.0.0`, includes every eligible lap in lap-number
order. The reference and comparison selections do not affect it. Fewer than
three eligible laps produces an unavailable result with the raw official
timings intact. Otherwise, lap, sector, and (when the catalog matches) turn
durations include minimum, maximum, median, and unscaled median absolute
deviation (MAD). Turn durations interpolate elapsed time at exact entry and
exit distances from the retained lap samples and official finish time.

A braking event belongs to the turn containing its minimum-speed distance
inclusively. At a shared boundary, the nearest apex wins, then the lower turn
number. Within a turn, the raw selection is the event nearest the apex, then
the lower event index. The JSON retains every candidate. An event summary
requires exactly one complete event (with detected throttle reapplication)
per eligible lap. The summary uses that complete event even if the raw
selection was closer to the apex; both indices are recorded. Otherwise the
event summary is unavailable, but the duration summary is still present.
With no matching catalog only the corner section is unavailable.

The least-squares trend uses one-based eligible-attempt ordinal and official
lap time in seconds. A negative slope means faster times over eligible
attempts; it does not explain why.

## Cross-circuit validation

`f1-telemetry-validate` applies the same algorithm to a strict, versioned
manifest of local captures. Each case freezes the capture SHA-256 and byte
size, track identity and length, datagram and normalized-sample totals,
eligible laps, fastest reference, and comparison laps. Decode errors,
unmatched lap or telemetry frames, and finish-delta errors above 1 nanosecond
are always failures.

Quality measurements are calculated independently for every capture. Matched
region coverage divides regions with a matched driving event by all loss
regions. Event-evidence coverage also counts regions containing an explicit
one-sided event. Unmatched-event rate divides all unmatched reference and
comparison events by all detected reference and comparison events across the
lap pairs. A capture with no regions receives full region coverage; a capture
with no events receives a zero unmatched-event rate.

Version 1 gates require matched-region coverage of at least 0.65,
event-evidence coverage of at least 0.80, and unmatched-event rate of at most
0.30. Diagnostic counts are reported but not frozen in the manifest. The JSON
and Markdown validation files contain no execution timestamp and are created
through a temporary sibling directory followed by an atomic rename.
