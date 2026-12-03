# Local app Settings (v1)

The Settings page (`/settings`) of the local recording app has five parts:
the UDP port, Xbox connection help, a storage summary, a verified rebuild
of the session index, and the derived analysis cache. It adds no runtime dependencies and accepts no path,
shell, file or upload input from HTTP.

## UDP port

- Default `20777`. Only JSON integers from 1 to 65535 are accepted; anything
  else (text, numeric strings, floats, booleans, 0, 65536, negatives) returns
  HTTP 400 and the previous value is kept. The Settings page applies the same
  rule before sending (digits only, 1 to 65535) and explains an invalid entry
  without a request; the server stays the authority.
- `POST /api/app/v1/settings/udp-port` with `{"udp_port": <int>}`, behind the
  same Host, Origin and per-instance CSRF checks as every other mutation.
- Saved atomically to `data/app/settings.json`
  (`{"schema_version": 1, "udp_port": N}`): written to a temporary file in the
  same folder, fsynced, renamed over the old file, then the folder is fsynced.
  This file is app-state config only. The app-state SQLite schema is not changed.
- A new port applies to the **next** connection check or recording. A running
  probe or recording keeps the port recorded in its job snapshot.
- Changing the port is allowed while another operation runs, because it never
  affects that operation.
- At startup, `--udp-port N` overrides the saved value for that run only and is
  never written. Saving a port on the Settings page during such a run switches
  this run to it at once and writes it, so later starts use it unless they are
  given the option again. Without the option, the saved value is used. If
  `settings.json` is unreadable or unsupported, the app uses 20777 and the
  Settings page says so. A symlinked settings file stops startup, as any other
  symlinked managed path does.

## Xbox connection help

A checklist for F1 25 **Settings → Telemetry Settings**:

- UDP Telemetry on
- Broadcast Mode off
- UDP IP Address set to this Mac's address
- UDP Port set to the current port
- UDP Format 2025 (the only format the probe accepts)
- Any send rate

The LAN address comes from the kernel's route to an RFC 5737 documentation
address (`192.0.2.1`), using a UDP socket that is connected but never sent on.
No packet leaves the Mac and no DNS lookup is made. Only a private,
non-loopback, non-link-local IPv4 address is shown. Otherwise the page says the
address is unknown and explains how to find it in System Settings. A VPN can
change which address is chosen.

## Storage

The storage summary is read-only. It covers the fixed managed folders under the
data directory:

| Folder | What is counted |
| --- | --- |
| `captures/` | `.f1cap` recordings |
| `analysis/` | result folders |
| `library/` | index files |
| `app/` | state files |

For each folder the page shows the size of all regular files. Symlinks are never
followed. A folder that cannot be read is shown as unreadable. A folder whose
subfolders cannot all be read is shown as partial. Neither case is an error for
the page.

## Session index rebuild

`POST /api/app/v1/index/rebuild` with `{"request_id": <32 hex>}` starts a
`rebuild_index` job through the app's single background operation, holding the
operation lease:

- Busy work returns HTTP 409.
- A duplicate request ID returns the same operation.
- Reading status or reloading the page never cancels the job.
- `GET /api/app/v1/jobs/<id>` reports the job's state, stage, elapsed time and
  `results_checked`/`results_total`. No percentage is reported.
- Cancel with the usual `POST /api/app/v1/jobs/<id>/stop`.
- `GET /api/app/v1/settings` returns the port, LAN address, storage and the
  running or most recent rebuild job.

The rebuild indexes these result folders:

- Every result folder under `data/analysis/`.
- Folders the previous index referenced elsewhere, for example earlier CLI
  imports. These are kept only while they still exist. Missing ones are dropped,
  and the summary counts them.

### Rebuild steps

1. With the library writer lock held, the rebuild creates a fresh index in a
   temporary folder next to the live one.
2. It verifies and indexes each result one by one, checking for a cancel request
   between results.
3. It carries over setup experiments.
4. It runs the full `verify_library` check.
5. Only then does the job enter "finishing", after which it can no longer be
   cancelled. The new file atomically replaces the old index.

If any result fails verification, storage fails, or a cancel is accepted before
"finishing", the previous index is kept byte for byte. If the previous index is
unreadable, it can still be replaced by a verified rebuild. Scratch folders left
by an interrupted rebuild are removed at the start of the next one.

While a rebuild runs, the Sessions page shows it in its operation panel, using
that panel's generic verification wording.

## Analysis cache

The analysis cache (`cache/` under the data directory, see
`docs/analysis-cache-v1.md`) holds derived data only. Results are identical
with or without it.

- `GET /api/app/v1/settings` returns `cache` (`state` empty/ok/incomplete/
  unreadable, `items` entry count, `files`, `size_bytes`) and `cache_clear`,
  the running or most recent clear job. Only the cache's own files are
  counted, symlinks are never followed, and no path is returned. The storage
  table shows the same numbers as an "Analysis cache" row; the `storage` list
  itself is unchanged.
- `POST /api/app/v1/cache/clear` with `{"request_id": <32 hex>}` starts a
  `clear_cache` job as the app's single background operation under the
  operation lease, with the same Host, Origin and CSRF checks. Busy work
  returns HTTP 409, a duplicate request ID returns the same operation, and a
  page reload never cancels it. While it runs, no analysis can use the cache.
- The job checks that the data folder is unchanged and the cache folder has
  no symlink in its path, then (stage "Removing cache entries", state
  `finishing`) deletes only regular files with the cache's own names. Once
  deletion begins it cannot be cancelled (HTTP 409 Finishing); it removes a
  few files at most. A symlinked or unreadable cache folder fails the job with
  nothing deleted. Recordings, analysis results, the session index, app state
  and settings are never touched, and the completion message says so,
  including how many files and bytes were removed.
