# Read-only capture inventory

`capture_inventory` discovers existing recordings and inspects their raw
integrity and session metadata. It does not run lap analysis, decide lap
eligibility, create jobs, persist metadata, or change a recording. The browser
registry and background-operation adapter are a separate integration step.

## Discovery

`discover_captures(root, *, excluded_basenames=frozenset())` returns immutable,
basename-sorted `CaptureCandidate` objects for direct regular `.f1cap` files
(case-insensitive suffix). It does not recurse, read file contents, hash, or
decode. Symlinks and nonregular entries are omitted. Exclusions are checked
before stat, so active recordings are not inspected.

Candidates contain basename, size, modification time as a decimal nanosecond
string, and `verification="unverified"`. Stat hints are never proof of raw
integrity or trusted cache identity. A previously verified file can change.

## Inspection

`inspect_capture(root, basename, *, excluded_basenames=frozenset(),
stop_event=None, on_progress=None)` reads the source once. It uses the existing
F1CAP header and CRC-checked record parser while hashing every exact source
byte with SHA-256. Reads are bounded by the initial file size, even if the
source keeps growing. The parser retains at most a UDP payload at a time;
inspection retains only one UID and one Session metadata tuple plus bounded
conflict flags and counters. It never normalizes or retains lap samples.

The result's `status` describes raw framing and source stability:

| Status | Meaning |
| --- | --- |
| `verified` | Entire source scanned, framing/CRC valid, source identity unchanged |
| `invalid` | Truncated header/record or invalid framing/checksum |
| `unsupported` | Unsupported F1CAP format version |
| `cancelled` | Caller requested cancellation before successful completion |
| `changed` | Source file or managed directory changed during inspection |

Unsafe names/root components, symlinks and nonregular sources raise
`InventoryPathError`. Missing sources and read/storage errors raise ordinary
catchable OS exceptions. No file is repaired, deleted, moved or rewritten.
Unsuccessful results carry diagnostic counts but no verified SHA, creation
time, duration, track metadata or session UID. Callers must not replace their
last successful stored metadata with partial observations.

`source_sha256` is populated only after successful full raw validation.
`created_unix_ns` comes from the F1CAP header. `observed_duration_ns` is the
maximum minus minimum observed capture timestamp, not an assumption that the
wall clock moved forward, and is unavailable for a header-only capture.
Both time fields and `session_uid` use decimal strings to preserve exact
values above JavaScript's safe integer range.

`support` separately describes the observed packet/session evidence:

- `unknown`: no unambiguous Session metadata is available, including empty
  captures. Unknown does not mean compatible.
- `time_trial`: the single observed session has unambiguous Time Trial mode.
- `unsupported_session_mode`: another or unknown mode was recorded.
- `multiple_sessions`: at least two UIDs were established by strictly decoded
  Session, Lap Data, Car Telemetry or Session History packets; no one session
  is silently selected.
- `unsupported_packet_contract`: a complete header has an unsupported
  format/year/version/packet ID/player identity.
- `conflicting_session_metadata`: track, length or mode changed within the
  observed evidence.
- `invalid_session_metadata`: Session decode/range validation failed.
- `invalid_packet_evidence`: a Lap Data, Car Telemetry or Session History
  packet failed its existing strict decoder.
- `unverified`: the raw scan did not finish successfully.

**Neither `verified` nor `time_trial` means the capture has eligible laps or
is ready for analysis.** The analyzer must still validate current source
bytes, packet evidence, lap structure and session policy. Unknown/malformed
UDP is retained in the source and counted diagnostically. Metadata is not
guessed from filenames, other captures or real-world circuit lengths.
`session_count_lower_bound` is deliberately bounded: 0, 1, or 2 (at least two),
not an unbounded set of arbitrary UIDs.

Optional packet headers do not establish an analysis session by themselves.
For example, the locked Spa recording begins with 42 UID-zero button events
before its sole actual Time Trial session. These packets remain raw records
and increment `non_session_evidence_packets`; they do not manufacture a second
session. Header-only malformed core packets likewise cannot establish a UID;
their failed strict decode is explicit. A valid UID-zero Session/core packet
does establish UID zero, so it is never globally discarded or majority-voted
away. This evidence boundary does not change the analyzer's selection rules.

## Cancellation, progress and ownership

Progress is an immutable snapshot of verified records read, exact bytes read,
and initial source size; no synthetic percentage is generated. The observer
runs initially, every 256 records, and at successful EOF. Ordinary observer
exceptions are counted and ignored; callbacks must return promptly.
Cancellation is checked before bounded reads and before success. Process
control exceptions are not swallowed. The inspector closes only its own
descriptors.

The caller must hold the application's exclusive expensive-operation lease
throughout inspection and exclude active recordings. The service does not
acquire the lease or know the runtime's jobs, so it can be used without
importing the web server. It accepts only a trusted managed root and a direct
basename, never a browser-supplied filesystem path. Every root component is
opened without following symlinks; source opening is relative to its directory
descriptor with no-follow/nonblocking flags and a regular-file check. Source
descriptor/path device, inode, size, mtime and ctime are compared at the end,
and the directory path is reopened without symlinks to reject substitution.
These checks describe the scan interval; later use must revalidate identity.

## Browser registry listing

`app_inventory.CaptureInventory.list()` registers newly discovered files with a
random opaque ID. Registration is idempotent under concurrency: two listings
(two tabs, or status polling and Sessions) may both see a new file as unknown,
so the insert is `ON CONFLICT(basename) DO NOTHING` and the rows are re-read in
the same transaction. The first committed row wins and every caller returns its
ID; the schema is unchanged.

Each recording's analysis results carry the stored reference and compared laps
from the library index (`reference_lap`, `comparison_laps`, `label`, e.g.
"Reference lap 3 · laps 1, 6"; `null` laps when a result has no single
reference). Sessions shows that label as the visible link text when a recording
has several results, and the analysed-sessions list shows it under each row's
track and counts results and recordings separately when they differ. These are
display-only reads; nothing is recomputed.

If the Recordings folder (`captures/`) can't be read, the listing answers 503
with "The Recordings folder (captures/) can’t be read. Check this folder’s
permissions, then try again." (or, for any other read error, to check that it
exists and its disk is available), matching the folder Settings reports as
unreadable, rather than a generic storage message.

## Caller-owned record streams

`capture_format.iter_capture_records(file, *, allow_truncated_tail=False)`
exposes the existing record parser without changing its branches or format.
The caller must first call `read_capture_header(file)` and leave the stream
positioned after the validated header. The stream must support `read()` and
`tell()`. The iterator neither closes nor rewinds it. `iter_capture(path)`
continues to own its file/header and delegates to this record iterator;
strict CRC failures and optional truncated-tail recovery remain unchanged.

## Evidence

Focused tests use the production writer, decoder and record parser to prove
byte preservation, discovery without content reads, malformed/unsupported
evidence, bounded streaming, cancellation, observer faults, file replacement,
same-size mutation, directory substitution, symlink/nonregular rejection and
stream/path parser equivalence. Synthetic tests are not real Xbox validation.
