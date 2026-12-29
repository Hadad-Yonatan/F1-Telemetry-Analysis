# Local recording app

Install the existing optional library extra, then run from the project:

```sh
python -m pip install -e ".[library]"
python -m f1_telemetry.local_app
# Installed command: f1-telemetry-app
```

Open http://127.0.0.1:8765. Enable F1 25 UDP telemetry on the Xbox, use the
Mac LAN address and UDP port 20777, then drive onto the track. Check connection
performs a bounded 15-second probe without creating a capture. Start recording
preserves preflight and subsequent datagrams; Stop waits for safe file closure.
Recordings continue when the browser refreshes or closes. Incoming traffic
becomes stale after three seconds of silence, but this does not stop recording.
A successful probe is labelled as the last check result, not a continuous monitor.

`--port`, `--udp-port` and `--data-dir` are server startup options; `--udp-port`
overrides the saved UDP port for that run only. The only receiver setting a
browser request can change is the UDP port for the next connection check or
recording, from Settings (see `docs/local-settings-v1.md`). Browser requests
cannot choose filesystem paths, upload files or execute shell commands. HTTP host choices are loopback only. The optional extra
remains separate from the core offline analyzer.

On a Mac, the double-click launcher in the repository root
(**Start F1 Telemetry.command** / **Stop F1 Telemetry.command**) starts, reuses
or quits the app for a set-up checkout; see `docs/launcher-v1.md`. The app
answers `GET /api/app/v1/instance` with its name and a per-run identifier, and
`POST /api/app/v1/shutdown` (same Origin and CSRF checks as other mutations)
quits it unless an operation is running. While running it keeps an owner-only
`data/app/server.json` describing the run for the launcher.

## Navigation and status

The app has four primary sections: Record (`/`), Sessions (`/sessions`),
Analysis (`/analysis`) and Settings (`/settings`). Every full-app page except
Record shows a status board under the navigation. It renders a server-side
snapshot of the current or last operation, then polls the read-only status
endpoint once per second. Moving between pages never starts, stops or changes an
operation; only the Record page offers Start, Check connection and Stop. If the
status endpoint cannot be reached, the board says so instead of claiming that a
recording stopped; Record shows the same "Can’t reach the local app" heading and
body, hides the last operation's figures and recovers when the app answers again.

The status endpoint also reports the running background operation
(`operation`, from memory) and `recovering`. While a verification, analysis or session-index
rebuild runs (or a restarted app is still recovering), the board names it and
Record disables Start recording and Check connection with the reason and where
the work can be cancelled: Sessions for every kind, the lap selection page for
an analysis, Settings for a rebuild. If those fields are missing the buttons
stay enabled and the server's 409 still refuses the start with the same wording.

The Analysis page itself runs nothing: it explains how to start an analysis
from Sessions and lists the analysed recordings, each linking to its Choose laps
page (`/analysis/<capture-id>`, see "Choosing laps and reference"). Settings
changes the UDP port used by the next connection check or recording, and offers
Xbox connection help, a storage summary and a verified session-index rebuild
(see `docs/local-settings-v1.md`); it also links to the experimental Setup
experiments pages, which are outside the primary Time Trial navigation.

The visual system is documented in `DESIGN.md`. Fonts are bundled for offline
use: Overpass (The Overpass Project Authors,
https://github.com/RedHatOfficial/Overpass) under the SIL Open Font
License 1.1; the licence text ships in `library_assets/fonts/`.

## Ownership and storage

One runtime owns `data/app/server.lock` for its lifetime. Every probe or recording
holds `data/app/operation.lock`; another operation returns HTTP 409. A small
SQLite app registry, `data/app/app.sqlite3`, is separate from the rebuildable
analysis library. It stores generated operation/capture identifiers and states,
not raw telemetry. Captures use generated no-overwrite filenames in
`data/captures`. Before a recording starts listening, the app creates and removes
one exclusive temporary file in that folder; if it cannot, the start is refused
(HTTP 503, no job) with a permissions message. A recording whose file could not
be created reports that nothing was saved. Data directories must be real local directories without symlink
components. The app rejects changed managed-directory identities; do not move
or replace these directories while it is running. Other programs running as the
same OS user are trusted; this is not a filesystem sandbox against that user.

The registry commits accepted work before the receiver thread starts. A repeated
request identifier returns the same operation; conflicting reuse is rejected.
Receiver callbacks update memory only. Final status commits after the receiver
closes, so a failed write, flush or registry transaction cannot produce Saved.
A final registry failure retains the raw file and reports an error. On restart,
nonterminal operations become Interrupted without resuming, deleting or repairing
raw files. This includes safely closed files whose final registry update failed.
Graceful SIGINT/SIGTERM waits for the receiver to close before releasing locks.
A hard process kill can leave a truncated final record; it is never labelled as
a completed capture on restart. Stop requests are safe and repeatable.

The application composes the existing read-only library. Its original factory
and `/api/v1` responses stay compatible; in the full app, sessions are at
`/sessions` and recording is at `/`. Existing verified artifact serving and
opaque-origin report sandbox remain unchanged.

## Browser authority

The app binds only to loopback, rejects untrusted Host values, and requires the
exact same Origin plus a per-instance token on every `/api/app/v1` mutation.
There is no wildcard CORS. Full-app pages permit only same-origin scripts, fonts
and status requests, with no inline script; the report page additionally permits
only a same-origin frame. Report artifacts retain their stricter sandbox CSP and
cannot read the parent document or its token. The standalone library server
keeps its script-free page policy and expanded session filters. Refresh the page after restarting the server so its
token belongs to the current instance. No accounts, cloud services, external
requests, public hosting or game control are added.

## API

Responses are schema 1 envelopes with `data` or `error`.

- `GET /api/app/v1/status`: current or most recent operation.
- `GET /api/app/v1/jobs/<id>`: one operation.
- `POST /api/app/v1/probe` or `/record`: JSON containing only a 32-character
  lowercase hexadecimal `request_id`, plus Origin and X-CSRF-Token headers.
- `POST /api/app/v1/jobs/<id>/stop`: empty JSON object and the same authority.
- `GET /api/app/v1/captures`: cheap enumeration of the managed capture folder
  merged with the registry, plus the running verification or analysis, if any,
  and whether the app is still recovering after a restart.
- `POST /api/app/v1/captures/<id>/name`: `{"display_name": text|null}`.
- `POST /api/app/v1/captures/<id>/archive`: `{"archived": true|false}`.
- `POST /api/app/v1/captures/<id>/verify`: `{"request_id": ...}`; cancel with
  the jobs stop endpoint.
- `POST /api/app/v1/captures/<id>/analyze`: `{"request_id": ...}` for the first
  (default) analysis, or `{"request_id": ..., "reference_lap": N,
  "comparison_laps": [N, ...]}` for a chosen selection; answers `{"job": ...}`
  (202 while running), or `{"job": null, "result": {...}}` (200) when the same
  selection already has a result. Cancel with the jobs stop endpoint, which
  answers 409 once the job is finishing.
- `GET /api/app/v1/captures/<id>/laps`: after the first analysis, every lap with
  its official time, eligibility and the engine's exclusion reason in plain
  words, the default selection, this recording's existing results and the
  running operation, if any; 409 before the first analysis.
- `GET /api/app/v1/instance`: `{"app": "f1-telemetry-app", "instance": id}`,
  for the launcher's identity check.
- `POST /api/app/v1/shutdown`: empty JSON object and the same authority; 202
  when the app will stop, 409 while an operation runs or when the app was not
  started with its server loop (see `docs/launcher-v1.md`).

No percentage is invented; stages, packet/byte counts and elapsed time are
reported. Success of the underlying recording service is not exposed as Saved
until the metadata transaction also succeeds.

## Recording inventory

The Sessions page lists raw recordings from the fixed managed capture folder
(`data/captures`). Listing uses the read-only `discover_captures` service: it
never reads file contents, skips symlinks/nonregular/unsafe names, excludes the
active recording, and registers newly seen files under random opaque 32-hex IDs
that are independent of file names and session UIDs. App-state schema version 2
(a single-transaction migration from version 1) adds `display_name`, a reversible
`archived` flag, a reserved `analysis_state` and `first_seen` to `captures`, and a
`capture_verifications` table of bounded metadata (no raw bytes). Titles and
archive never rename, move or delete raw files; there is no deletion.

Verification runs `inspect_capture` as a background operation that holds the
app-wide operation lease for its entire lifetime: any other recording, check or
verification gets 409, a repeated request ID returns the same operation, refresh
or tab close does not cancel it, and graceful shutdown cancels it. Its result and
final job state commit in one transaction, and only if no cancel was accepted
first. Changed, cancelled or failed runs store nothing. Stored metadata records
the file's device, inode, size and mtime and is deleted as soon as any of them
differs on a later listing. Multi-session, conflicting or malformed session
evidence and truncated/CRC-failing files are shown as Invalid with the reason.
Analysis results are linked when a library bundle's capture SHA-256 equals the
verified file digest. Verification jobs are not shown on the recording status
board, which remains about recording and connection checks.

While any background operation runs, Sessions shows one operation panel with
words for that operation: Verify (stage, elapsed, records and bytes read),
Analyse (stage and elapsed), and Index for a session-index rebuild started in
Settings ("Rebuilding the session index", stage, elapsed and results checked,
with Cancel rebuild). An operation it does not know is shown as Busy, without a
Cancel button. When an analysis becomes ready or an index rebuild finishes, the
server-rendered "All analysis results" list and its count refresh in place from the
same page and filters; if that refresh fails the list says it may be out of
date and offers a reload link.

## Browser analysis

An unverified recording offers **Verify and analyse**. The page runs the two
operations one after the other, so it must stay open until analysis has started;
the panel says so. If the page is left earlier, verification still finishes and
the row then offers Analyse. Analysis does not start if verification fails, is
cancelled, or finds no analysable Time Trial. *Verify only* is under More.

A verified, unchanged, single-session Time Trial recording with no library
result shows Analyse. Unverified recordings say Verify first; other session
modes or missing session data are Not analysable with the reason; multi-session
and other invalid recordings stay Invalid. The analysis is exactly the engine's
default for Time Trial: fastest valid lap as reference against every other valid
lap, motion `auto`, the bundled corner catalog and the strict `time-trial`
session policy. Its bundle bytes equal `write_analysis_bundle(analyze_capture(path,
motion="auto", session_policy="time-trial"), ...)` for the same file.

`app_analysis.py` spawns `python -m f1_telemetry.app_analysis` as a child that
writes only inside `data/app/analysis-jobs/<job-id>/`. The parent passes its held
operation-lease descriptor (the same open file description); the child confirms
the descriptor is the lock file and takes the lock non-blocking before any work,
otherwise it exits. The child also receives the read end of a pipe the parent
never writes: EOF (parent exit or cancel) makes it exit at once. One expensive
job runs at a time (409 otherwise); duplicate request IDs return the same job;
refresh or tab close never cancels.

Only the parent publishes. After the child exits it verifies the staged bundle
and the verified capture digest, then `begin_finishing` atomically refuses any
earlier-accepted cancel and durably records the job as `finishing` with its
bundle ID. It then renames the bundle to `data/analysis/<bundle-id>` and imports
it into the library index; the job is `ready` (and `captures.analysis_state`
`ready`) only after the import. A cancel before `finishing` reaps the child and
publishes nothing; after it, cancel returns 409 "Finishing" and is never
reported as cancelled. Other outcomes are `no_laps` (fewer than two comparable
laps), `failed` (a human message), `cancelled` and `interrupted`; the persisted
outcome is shown per recording. Status polling shows the stage and elapsed time,
never a percentage.

A deterministic engine refusal (listed in `app_analysis.REJECTIONS`: no lap
telemetry, no lap history, no two laps in the same conditions, no player
session, not a Time Trial, an incomplete lap trace, lap timing that doesn't
match telemetry) can never change on retry, because the verified bytes and
engine are fixed. A first analysis that ends in one is a lasting outcome:
`captures.analysis_state` stores
`rejected:<algorithm version>:<code>:<capture sha256>` (no schema change), the job ends `no_laps` (lap-related codes) or `failed` with the full
reason, and Sessions shows "No comparable laps" or "Not analysable" with the
short reason as `analysis_note`, `can_analyse` false and no retry button. A new
first analysis of the same bytes, and the lap selection API, answer 409 with
that reason. The outcome is tied to the digest and the engine: if the file
changes and is verified again, or the analysis algorithm version changes (or
the stored value has another format), it no longer applies and the recording
can be analysed again. Any other refusal, a crash, or an I/O
fault stays a retryable `failed` analysis ("Analyse again").

On startup the server reconciles analysis jobs once, holding the operation
lease: a `finishing` job, or one whose library import failed, whose bundle
verifies under its recorded ID is imported (exactly once) and becomes `ready`;
any other unfinished analysis becomes `interrupted` and is never rerun. If an
orphaned child still holds the lease, the new server starts in Recovering: it
never kills by PID, refuses new operations with 409 and reconciles as soon as
the child releases the lease. Job-owned staging is removed only after its child
has exited (or the lease is held again).

## Choosing laps and reference

After the first analysis, `/analysis/<capture-id>` lists every lap from the
library index of an existing result (lap eligibility is a property of the
recording, identical in every result): lap number, official time, Eligible or
Excluded with the engine's reason in plain words (`incomplete`, `officially
invalid`, `incomplete timed trace`; any other reason is shown as given). The
default selection is the engine's: the fastest eligible lap (ties by lap
number) against every other eligible lap. The user picks any eligible lap as
reference and a non-empty set of other eligible laps; the reference's compare
box is disabled. The selection lives in the URL
(`?reference=N&compare=a,b`): every change pushes a history entry, so refresh
restores the view and back/forward step through earlier selections without
sending anything. A link naming unusable laps explains why and shows the
default instead.

Running a selection posts it to the analyze endpoint. The server validates it
against the recording's laps and answers 400 for malformed values (non-integer,
boolean, string, out of range, missing or extra fields) and 422 for an empty
set, a duplicate, the reference among the compared laps, or an unknown or
ineligible lap (laps of another recording are unknown here); it also requires
the verified, unchanged file (409 otherwise). The comparison laps are sorted, so
order never creates a different result. The run uses the same child, lease,
cancel/finishing, recovery and publication path as the first analysis, with
`--reference`/`--compare` passed to `analyze_capture(path, motion="auto",
session_policy="time-trial", reference_lap=N, comparison_laps=[...])`; its bundle
bytes equal that call's `write_analysis_bundle` output. A sorted explicit
default selection produces exactly the first analysis's bytes.

Result identity is the bundle ID (the digest of the analysis bytes), so each
distinct (recording, reference, comparison set, engine) is its own immutable
bundle in `data/analysis/`; earlier results are never replaced. An identical
request returns the existing result without a new job when a bundle in the
managed analysis folder with the current algorithm version has the same
reference and comparison laps and still verifies on disk (a damaged one is
re-run, which sets it aside as below); while it is still running, it returns the
running operation; a repeated request ID returns its original operation. Any
other selection while an operation runs gets 409. A failed, cancelled or
restart-interrupted selection run never changes the recording's analysis state.

If a result folder already exists under the same bundle ID but no longer
verifies (damaged on disk), publication moves it aside, under the lease, to
`data/analysis/.quarantine-<bundle-id>-<job-id>` (never deleted; library
rebuilds skip dot-folders) and publishes the fresh bundle in its place, so
analysing again after an unrecoverable restart now succeeds.

## Verification boundary

Automated proof uses production loopback UDP sockets, actual CLI processes and
Chromium. It covers no-file connection checks, exact preflight/active payloads,
empty datagrams, silent stop, two tabs/refresh, stale recovery, duplicate requests,
lock ownership, graceful shutdown, hard-kill recovery, registry/storage failures,
request authority and report isolation, plus real parent kill/restart, orphan
recovery and cancel/publication races for browser analysis. It does not validate
a real Xbox session.
Telemetry analysis and capture/schema contracts are unchanged.
