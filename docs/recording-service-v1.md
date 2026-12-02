# Local recording service

`f1_telemetry.capture.record_capture(path, *, stop_event=None, on_status=None, ...)`
is a blocking, quiet API for a caller-owned worker thread. The caller supplies a
`threading.Event` and sets it to request stopping. Socket waits are at most
250 ms, including while no telemetry arrives. This bounds receive polling;
filesystem flushes and caller callbacks are not time-bounded.

The API preserves F1CAP v1 and uses the existing `CaptureWriter`. It saves each
received datagram before inspection, including unknown or malformed packets and
empty payloads. Required connection evidence is unchanged from the CLI.

## Outcomes and errors

`CaptureOutcome.status` is `cancelled` when stopped before file creation,
`timed_out` when preflight expires, `buffer_full` when preflight cannot retain
another datagram, or `saved` after normal stopping and successful writer/socket
closure. Only `saved` carries a completed output path. It also contains final
`ProbeStats` and `observer_error_count`.

`CaptureServiceError` is a catchable `OSError` with `code` (`bind_failed` or
`io_failed`), diagnostic stats, and an output path when a file remains. A storage
failure never emits a saved status. A failed recording may leave an interrupted
capture; the service does not delete or repair original evidence. Existing
paths, including dangling symlinks, raise `FileExistsError` without binding or
changing their contents. Invalid configuration raises `ValueError`.

The service never prints and never raises `SystemExit`. The existing
`run_capture()` command-line adapter retains printed progress, Ctrl+C handling,
preflight cancellation exit 130, preflight failure exit 1, and refusal to
overwrite. A stop after creation closes the recording and returns `saved`, not
`cancelled`.

## Observations

`CaptureStatus` contains a state (`waiting`, `connected`, `recording`,
`stopping`, `saved`), elapsed seconds, records written, an isolated copy of
stats, and remaining preflight seconds when waiting. Recording snapshots are
emitted at receive polling intervals; preflight progress uses its existing
2-second reporting interval. No status points to live mutable service stats.

Observers run synchronously and must return promptly. Their ordinary
`Exception` failures are counted and ignored so a broken view does not abort
packet preservation. The final result reports the count. Process-control
exceptions are not swallowed as observer failures. Ctrl+C at a receive boundary
stops normally; an interrupt during writing or flushing propagates and never
reports the file as saved. There is no implied task
queue, persistence, browser transport, or automatic shutdown mechanism: those
belong to the application that owns the thread and stop event.

## Bounded preflight

Preflight defaults to 15 seconds, at most 16 MiB of payloads and 65,536 buffered
datagrams. Both limits are checked before appending the next datagram; exact
limits are accepted. The record-count limit bounds Python metadata even for
empty/short packets. Overflow returns `buffer_full` and creates no capture.
No preflight data is silently dropped to make recording succeed.

Diagnostic counters retain at most 256 initial unexpected identities per map,
plus reserved F1 25 identities (bounded by the one-byte packet ID). Valid F1 25
connection evidence remains countable after arbitrary junk traffic. The
`diagnostic_updates_omitted` field explicitly counts omitted counter updates;
it is not an estimate of distinct identities or a complete format inventory.
Aggregate byte, malformed-packet and per-packet-ID counts remain available.
This limit also applies during longer recordings; it does not filter raw bytes.

## Connection checks

`probe.check_connection(socket, *, timeout, stop_event=None, on_progress=None,
...)` is the quiet cancellable primitive for a bounded connection check. It
restores the caller's original socket timeout. An interrupted result includes
explicit stop-event cancellation or Ctrl+C. Progress observers receive copied
stats, and their ordinary exceptions are counted in the result.
`wait_for_connection()` remains the CLI progress adapter. `bind_udp_socket()`
raises `UdpBindError`, while command-line entry points translate it into an
actionable exit message.

## Evidence and boundaries

Automated tests exercise production receiver sockets on loopback, exact
preflight/active payload round trips, cancellation during silence, no-file
preflight outcomes, cap boundaries, observer faults, and storage/bind errors.
These tests do not constitute real Xbox or game-mode capture validation.
