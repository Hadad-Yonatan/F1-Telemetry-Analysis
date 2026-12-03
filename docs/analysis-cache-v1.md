# Analysis cache, version 1

The analysis cache makes repeat analyses of the same capture faster. It may
only change speed: canonical analysis output is byte-identical with no cache,
a cold cache and a warm cache. The cache is disposable; deleting the cache
directory at any time is safe.

## What is cached

One entry holds the intermediates `analyze_capture` builds before lap
selection, never final comparison results:

- the prepared session (eligibility, lap traces, session context, policy
  selection, race evidence and normalization summary);
- in core mode (`motion="off"`), the normalized samples the session refers to;
- in composite mode (`motion` auto or required), every normalized frame with
  its optional Motion and Motion Ex groups, plus composite coverage and core
  statistics. All frames are kept, because the motion timing line uses the
  frame just before a retained lap start.

Reference lap, comparison laps, `AnalysisConfig`, corner catalog and
cross-context choices therefore always recompute from the intermediates.

On load, lap-trace samples are the same objects as the composite core rows
(motion analysis joins them by object identity), and every frame keeps its
order and values.

## Keys and verification

Entries live in one SQLite file per request, named from a hash of the cache
schema, the absolute capture path, the mode and the session-policy request.
The name is only a lookup hint. An entry is used only when all of these hold:

- the stored key equals the request key: cache schema `1`, capture format
  `F1CAPv1`, packet format `2025`, packet version, core schema
  `normalized-sample-v1`, composite schema (composite mode only), mode,
  session policy, the experimental opt-in, and an implementation fingerprint
  (SHA-256 of the decoder, normalizer, composite, context, policy and analysis
  source files plus the `f1-packets` and Python versions), so any code change
  invalidates older entries;
- the capture's size equals the stored size (a cheap early reject), and the
  whole capture, hashed again now, has the stored SHA-256. File metadata
  alone is never trusted, and a capture whose identity, size or times change
  while it is hashed is not served;
- the entry's schema is exactly the expected two tables, its header and
  bounds are valid, its chunks are contiguous, and the SHA-256 over metadata
  and framed chunks matches;
- the requested policy, reselected from the stored session type, is the
  stored policy. A hit never grants experimental permission that the current
  request did not give.

A miss hashes the capture while it decodes and CRC-checks records, in one
streaming pass, and also hashes the existing context scan. The entry is
written only when both passes saw the same, unchanged file. Hits and stable
misses build the capture identity from that hash, so no extra hashing pass
runs.

## Storage format

No pickle or other object deserialization is used.

- Metadata is JSON. Containers are tagged (tuple, list, mapping, bytes), and
  objects are rebuilt only from a fixed whitelist of the project's own
  dataclasses with exactly their declared fields. Floats use Python's exact
  round-trip representation.
- Samples are fixed-layout little-endian binary rows (signed 64-bit integers,
  unsigned 64-bit session UID, IEEE doubles, booleans). Every value is checked
  to be exactly `int`, `float` or `bool` before writing. Each row has one flag
  byte plus the original 60-byte Motion and 244-byte Motion Ex wire layouts.
  Rows are written in zlib-compressed chunks of 4096.
- Reads are bounded: entry at most 1 GiB, metadata 64 MiB, chunk 32 MiB,
  20 million rows, nesting depth 64. The entry is opened without following
  symlinks, read into memory and opened with `query_only` on and
  `trusted_schema` off.
- Writes go to a new temporary SQLite file in the cache directory, are
  fsynced, and atomically replace the entry. Interrupted or failed writes
  leave no entry and remove the temporary file. At most 32 entries are kept;
  the least recently used entries and day-old temporary files are removed. A
  verified hit sets its entry's modification time to now (through the open
  descriptor, never a symlink), so eviction follows last use, not write time.
  Failing to update that time never fails the hit.

## Failures

Any cache problem means "recompute": a missing, stale, wrong-version,
corrupt, truncated or oversized entry; missing or duplicated chunks; an
unknown stored type; a changed or changing capture; an unreadable or
unwritable directory; a symlinked cache directory or entry; or an injected
error. The analysis result is then exactly the uncached result, and the next
run tries to store again. Errors in the capture itself are raised exactly as
without the cache.

The cache directory must be a resolved real directory. A directory that is a
symlink, or that has one in its path, is never read or written.

## Interfaces

- Python: `analyze_capture(..., cache=None)` writes nothing.
  `analyze_capture(..., cache=AnalysisCache(directory))` uses the cache; the
  directory is created only on the first store. Counters (`cache.stats`:
  hits, misses, stores, write failures, rejected entries, unstable sources,
  last outcome and reason) stay on the object and never enter results or
  artifacts.
- Command line: `f1-telemetry-analyze` uses `data/cache` by default, or
  `--cache-dir PATH`; `--no-cache` disables it. The two options are mutually
  exclusive. A one-line cache outcome is printed on stderr.

## Local app

- The app's analysis worker passes an explicit `AnalysisCache` for the fixed
  folder `cache/` under the app's data directory (`--cache-dir`, set only by
  the parent; nothing comes from HTTP). The folder is created on the first
  store; a symlinked or unusable folder means the analysis runs uncached.
- If the cache object cannot be created the worker analyses without it.
  Otherwise the analysis runs exactly once: cache load and store faults are
  already turned into a recompute inside the cache, and genuine engine or
  capture failures are reported exactly as without the cache, never retried.
- The job snapshot records `cache` as `hit`, `miss` or `off` for information
  only; it never enters results or artifacts. Lease, cancel, finishing and
  recovery are unchanged: the cache is read and written only by the worker
  while it holds the operation lease.
- Settings shows the entry count and size and can clear the cache (see
  `docs/local-settings-v1.md`). Clearing removes only regular files with the
  cache's own names (`<40 hex>.analysis-cache.sqlite3` entries and
  `.tmp-analysis-cache-*.sqlite3` temporaries) through a descriptor of the
  real cache folder. Other files, subfolders and symlinks are left alone, and
  a symlinked cache folder is refused.
- Measured performance (Monaco, motion required): see the Task 12 pull
  request; the numbers are machine-specific and are not repeated here.
