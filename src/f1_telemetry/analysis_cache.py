"""Verified, opt-in, disposable cache of prepared analysis intermediates.

The cache stores the prepared session plus the normalized (and, with motion,
composite) intermediates of one capture, never final comparison results, so
reference, comparison, configuration and catalog choices always recompute.

Correctness rules (see docs/analysis-cache-v1.md):

* A hit is used only after the whole source capture is hashed again and its
  SHA-256 equals the stored key; file metadata alone is never trusted.
* A miss hashes and CRC-decodes the capture in a single streaming pass; the
  existing context scan is hashed too, and only a stable source is stored.
* Every stored value is plain typed data: JSON for whitelisted dataclasses and
  zlib-compressed fixed-layout binary rows for samples. No pickle.
* Any cache fault (missing, stale, corrupt, truncated, unreadable, symlinked,
  failed write, injected error) means "recompute", never wrong output and
  never a failed analysis. Counters live only on the cache object.
"""

from __future__ import annotations

import base64
import hashlib
import json
import operator
import os
import re
import sqlite3
import stat
import struct
import sys
import tempfile
import time
import zlib
from dataclasses import dataclass, fields, is_dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

from f1_telemetry import (
    capture_format,
    composite_motion,
    context_decode,
    decode,
    experimental_policy,
    lap_analysis,
    motion_decode,
    normalize,
    probe,
    race_decode,
    race_policy,
    session_context,
    session_policy,
)
from f1_telemetry.capture_format import CaptureDigest, digest_capture, iter_capture_digest
from f1_telemetry.composite_motion import (
    COMPOSITE_NORMALIZATION_SCHEMA_VERSION,
    CompositeNormalizationResult,
    CompositeSample,
    normalize_composite_capture,
)
from f1_telemetry.lap_analysis import CaptureMetadata, PreparedSession, prepare_session
from f1_telemetry.motion_decode import MOTION_EX_PACKET_SIZE, MOTION_PACKET_SIZE, Motion, MotionEx
from f1_telemetry.normalize import NormalizationResult, NormalizationStats, NormalizedSample, normalize_capture
from f1_telemetry.session_policy import PolicyMode, select_session_policy

ANALYSIS_CACHE_SCHEMA_VERSION = 1
ENTRY_FORMAT = "f1-telemetry-analysis-cache"
NORMALIZED_SAMPLE_SCHEMA = "normalized-sample-v1"
CHUNK_ROWS = 4096

# Bounds applied before any stored byte is trusted or decoded.
MAX_ENTRY_BYTES = 1024 * 1024 * 1024
MAX_META_BYTES = 64 * 1024 * 1024
MAX_ROWS = 20_000_000
MAX_CHUNK_BYTES = 32 * 1024 * 1024
MAX_JSON_DEPTH = 64
MAX_ENTRIES = 32
STALE_TEMPORARY_SECONDS = 24 * 60 * 60

_ENTRY_NAME = re.compile(r"^[0-9a-f]{40}\.analysis-cache\.sqlite3$")
_TEMPORARY_PREFIX = ".tmp-analysis-cache-"
_SCHEMA = (
    ("chunk", "CREATE TABLE chunk(idx INTEGER PRIMARY KEY, data BLOB NOT NULL)"),
    (
        "entry",
        "CREATE TABLE entry(id INTEGER PRIMARY KEY CHECK (id = 1), format TEXT NOT NULL, "
        "meta BLOB NOT NULL, row_count INTEGER NOT NULL, chunk_count INTEGER NOT NULL, "
        "content_sha256 TEXT NOT NULL)",
    ),
)
_MOTION_SIZE = 60
_MOTION_EX_SIZE = 244

# Source files whose code decides the cached intermediates. Any edit to them
# changes the key, so stale entries from older code can never be served.
_IMPLEMENTATION_MODULES = (
    capture_format, decode, probe, normalize, composite_motion, motion_decode, context_decode,
    session_context, race_decode, race_policy, experimental_policy, session_policy, lap_analysis,
    sys.modules[__name__],
)
# Modules whose dataclasses may appear in a prepared session or coverage.
_DATACLASS_MODULES = (
    lap_analysis, normalize, composite_motion, context_decode, session_context, race_decode,
    race_policy, experimental_policy, session_policy, decode,
)


class CacheEntryError(ValueError):
    """A stored entry is unusable; the analysis recomputes instead."""


class CacheEncodeError(ValueError):
    """Intermediates cannot be stored exactly; the entry is not written."""


@dataclass
class CacheStats:
    """Per-object counters. They never enter analysis results or artifacts."""

    hits: int = 0
    misses: int = 0
    stores: int = 0
    write_failures: int = 0
    rejected_entries: int = 0
    unstable_sources: int = 0
    last_outcome: str = "unused"
    last_reason: str | None = None

    def summary(self) -> str:
        reason = f" ({self.last_reason})" if self.last_reason else ""
        return f"{self.last_outcome}{reason}"


@dataclass(frozen=True)
class PreparedIntermediates:
    """What analyze_capture needs before lap selection; capture is None if unverified."""

    composite: CompositeNormalizationResult | None
    session: PreparedSession
    capture: CaptureMetadata | None


@dataclass(frozen=True)
class _Request:
    source: Path
    composite: bool
    session_policy: str
    allow_experimental: bool


def _build_registry() -> dict[str, type]:
    registry: dict[str, type] = {}
    for module in _DATACLASS_MODULES:
        for value in vars(module).values():
            if (
                isinstance(value, type)
                and is_dataclass(value)
                and value.__module__ == module.__name__
                and value is not NormalizedSample
                and all(item.init for item in fields(value))
            ):
                registry[f"{module.__name__.rsplit('.', 1)[-1]}.{value.__qualname__}"] = value
    return registry


_REGISTRY = _build_registry()
_REGISTRY_NAMES = {cls: name for name, cls in _REGISTRY.items()}
_REGISTRY_FIELDS = {cls: tuple(item.name for item in fields(cls)) for cls in _REGISTRY.values()}


def _sample_layout() -> tuple[tuple[str, ...], struct.Struct, dict[str, type]]:
    codes = {"int": "q", "float": "d", "bool": "?"}
    kinds = {"int": int, "float": float, "bool": bool}
    names = []
    layout = "<"
    types = {}
    for item in fields(NormalizedSample):
        annotation = item.type if isinstance(item.type, str) else item.type.__name__
        names.append(item.name)
        # Session UIDs are unsigned 64-bit; all other integers fit signed 64-bit.
        layout += "Q" if item.name == "session_uid" else codes[annotation]
        types[item.name] = kinds[annotation]
    return tuple(names), struct.Struct(layout), types


_SAMPLE_NAMES, _SAMPLE_STRUCT, _SAMPLE_TYPES = _sample_layout()
_SAMPLE_GETTER = operator.attrgetter(*_SAMPLE_NAMES)
_SAMPLE_HAS_DICT = not hasattr(NormalizedSample, "__slots__")
if MOTION_PACKET_SIZE <= 0 or MOTION_EX_PACKET_SIZE <= 0:  # pragma: no cover - import guard
    raise RuntimeError("motion packet sizes must be positive")

_IMPLEMENTATION: str | None = None


def implementation_fingerprint() -> str:
    """SHA-256 over the code and dependency versions that build intermediates."""
    global _IMPLEMENTATION
    if _IMPLEMENTATION is None:
        digest = hashlib.sha256()
        for module in _IMPLEMENTATION_MODULES:
            source = Path(module.__file__).read_bytes()
            digest.update(module.__name__.encode() + b"\0" + len(source).to_bytes(8, "little") + source)
        try:
            packets_version = metadata.version("f1-packets")
        except metadata.PackageNotFoundError:
            packets_version = "unknown"
        digest.update(f"f1-packets={packets_version};python={sys.version_info[0]}.{sys.version_info[1]}".encode())
        _IMPLEMENTATION = digest.hexdigest()
    return _IMPLEMENTATION


def _key(request: _Request, source_sha256: str | None) -> dict[str, object]:
    return {
        "cache_schema": ANALYSIS_CACHE_SCHEMA_VERSION,
        "capture_format": capture_format.CAPTURE_VERSION,
        "packet_format": decode.F1_25_PACKET_FORMAT,
        "packet_version": decode.PACKET_VERSION,
        "core_schema": NORMALIZED_SAMPLE_SCHEMA,
        "composite_schema": COMPOSITE_NORMALIZATION_SCHEMA_VERSION if request.composite else None,
        "mode": "composite" if request.composite else "core",
        "session_policy": request.session_policy,
        "allow_experimental": request.allow_experimental,
        "implementation": implementation_fingerprint(),
        "source_sha256": source_sha256,
    }


def _entry_name(request: _Request) -> str:
    # The absolute path is only a lookup hint. Identity is the full source hash.
    hint = json.dumps(
        [ANALYSIS_CACHE_SCHEMA_VERSION, os.path.abspath(request.source), request.composite,
         request.session_policy, request.allow_experimental],
        separators=(",", ":"),
    )
    return hashlib.sha256(hint.encode()).hexdigest()[:40] + ".analysis-cache.sqlite3"


# --- typed JSON for whitelisted dataclasses ---------------------------------


class _Encoder:
    def __init__(self, rows: list[NormalizedSample], index: dict[int, int]) -> None:
        self.rows = rows
        self.index = index

    def ref(self, sample: NormalizedSample) -> int:
        position = self.index.get(id(sample))
        if position is None:
            position = len(self.rows)
            self.rows.append(sample)
            self.index[id(sample)] = position
        return position

    def value(self, value: Any, depth: int = 0) -> Any:
        if depth > MAX_JSON_DEPTH:
            raise CacheEncodeError("intermediate nesting is too deep")
        kind = type(value)
        if value is None or kind is bool or kind is int or kind is str or kind is float:
            return value
        if kind is NormalizedSample:
            return {"s": self.ref(value)}
        if kind is tuple:
            if value and all(type(item) is NormalizedSample for item in value):
                return {"r": [self.ref(item) for item in value]}
            return {"t": [self.value(item, depth + 1) for item in value]}
        if kind is list:
            return {"l": [self.value(item, depth + 1) for item in value]}
        if kind is dict:
            return {"d": [[self.value(key, depth + 1), self.value(item, depth + 1)] for key, item in value.items()]}
        if kind is bytes:
            return {"b": base64.b64encode(value).decode("ascii")}
        name = _REGISTRY_NAMES.get(kind)
        if name is None:
            raise CacheEncodeError(f"unsupported intermediate type {kind.__qualname__}")
        return {"o": name, "f": {key: self.value(getattr(value, key), depth + 1) for key in _REGISTRY_FIELDS[kind]}}


class _Decoder:
    def __init__(self, rows: tuple[NormalizedSample, ...]) -> None:
        self.rows = rows

    def row(self, position: object) -> NormalizedSample:
        if type(position) is not int or not 0 <= position < len(self.rows):
            raise CacheEntryError("sample reference is out of range")
        return self.rows[position]

    def value(self, value: Any, depth: int = 0) -> Any:
        if depth > MAX_JSON_DEPTH:
            raise CacheEntryError("stored nesting is too deep")
        kind = type(value)
        if value is None or kind is bool or kind is int or kind is str or kind is float:
            return value
        if kind is not dict:
            raise CacheEntryError("untagged stored container")
        if len(value) == 1:
            ((tag, body),) = value.items()
            if tag == "s":
                return self.row(body)
            if tag == "r" and type(body) is list:
                return tuple(self.row(item) for item in body)
            if tag == "t" and type(body) is list:
                return tuple(self.value(item, depth + 1) for item in body)
            if tag == "l" and type(body) is list:
                return [self.value(item, depth + 1) for item in body]
            if tag == "d" and type(body) is list:
                result = {}
                for pair in body:
                    if type(pair) is not list or len(pair) != 2:
                        raise CacheEntryError("malformed stored mapping")
                    result[self.value(pair[0], depth + 1)] = self.value(pair[1], depth + 1)
                return result
            if tag == "b" and type(body) is str:
                return base64.b64decode(body.encode("ascii"), validate=True)
        if set(value) == {"o", "f"} and type(value["f"]) is dict:
            cls = _REGISTRY.get(value["o"]) if type(value["o"]) is str else None
            if cls is None:
                raise CacheEntryError("stored type is not allowed")
            names = _REGISTRY_FIELDS[cls]
            if set(value["f"]) != set(names):
                raise CacheEntryError(f"stored fields do not match {value['o']}")
            return cls(**{name: self.value(value["f"][name], depth + 1) for name in names})
        raise CacheEntryError("unknown stored tag")


# --- fixed-layout sample and motion rows ------------------------------------


def _check_sample_types(chunk: list[NormalizedSample]) -> None:
    for name in _SAMPLE_NAMES:
        kinds = set(map(type, map(operator.attrgetter(name), chunk)))
        if kinds != {_SAMPLE_TYPES[name]}:
            raise CacheEncodeError(f"sample field {name} is not exactly {_SAMPLE_TYPES[name].__name__}")
    if set(map(type, chunk)) != {NormalizedSample}:
        raise CacheEncodeError("sample rows must be NormalizedSample")


def _encode_chunk(
    rows: list[NormalizedSample], groups: list[tuple[Motion | None, MotionEx | None]],
) -> bytes:
    _check_sample_types(rows)
    pack = _SAMPLE_STRUCT.pack
    try:
        core = b"".join([pack(*_SAMPLE_GETTER(sample)) for sample in rows])
    except struct.error as error:
        raise CacheEncodeError(f"sample value out of stored range: {error}") from error
    flags = bytearray(len(rows))
    motion = []
    motion_ex = []
    for position, (first, second) in enumerate(groups):
        if first is not None:
            if type(first) is not Motion or type(first.packed) is not bytes or len(first.packed) != _MOTION_SIZE:
                raise CacheEncodeError("unexpected Motion layout")
            flags[position] |= 1
            motion.append(first.packed)
        if second is not None:
            if type(second) is not MotionEx or type(second.packed) is not bytes or len(second.packed) != _MOTION_EX_SIZE:
                raise CacheEncodeError("unexpected Motion Ex layout")
            flags[position] |= 2
            motion_ex.append(second.packed)
    return zlib.compress(core + bytes(flags) + b"".join(motion) + b"".join(motion_ex), 1)


def _new_sample(values: tuple[Any, ...]) -> NormalizedSample:
    if not _SAMPLE_HAS_DICT:
        return NormalizedSample(*values)
    sample = object.__new__(NormalizedSample)
    # Same attribute order and values as the generated frozen __init__.
    sample.__dict__.update(zip(_SAMPLE_NAMES, values))
    return sample


def _decode_chunk(
    blob: bytes, count: int, with_motion: int,
) -> tuple[list[NormalizedSample], list[tuple[Motion | None, MotionEx | None]]]:
    limit = count * (_SAMPLE_STRUCT.size + 1 + _MOTION_SIZE + _MOTION_EX_SIZE)
    inflater = zlib.decompressobj()
    data = inflater.decompress(blob, limit + 1)
    if len(data) > limit or not inflater.eof or inflater.unused_data or inflater.unconsumed_tail:
        raise CacheEntryError("stored chunk has the wrong size")
    core_end = count * _SAMPLE_STRUCT.size
    flags = data[core_end:core_end + count]
    if len(flags) != count:
        raise CacheEntryError("stored chunk is truncated")
    if any(flag & ~3 for flag in flags) or any(flags[with_motion:]):
        raise CacheEntryError("stored motion flags are invalid")
    motion_count = sum(flag & 1 for flag in flags)
    ex_count = sum(flag >> 1 for flag in flags)
    motion_start = core_end + count
    ex_start = motion_start + motion_count * _MOTION_SIZE
    if len(data) != ex_start + ex_count * _MOTION_EX_SIZE:
        raise CacheEntryError("stored chunk length does not match its rows")
    samples = [_new_sample(values) for values in _SAMPLE_STRUCT.iter_unpack(data[:core_end])]
    groups = []
    motion_at = motion_start
    ex_at = ex_start
    for flag in flags[:with_motion]:
        first = second = None
        if flag & 1:
            first = Motion(data[motion_at:motion_at + _MOTION_SIZE])
            motion_at += _MOTION_SIZE
        if flag & 2:
            second = MotionEx(data[ex_at:ex_at + _MOTION_EX_SIZE])
            ex_at += _MOTION_EX_SIZE
        groups.append((first, second))
    return samples, groups


def _content_digest(meta: bytes) -> Any:
    digest = hashlib.sha256()
    digest.update(len(meta).to_bytes(8, "little"))
    digest.update(meta)
    return digest


def _frame_chunk(digest: Any, index: int, blob: bytes) -> None:
    digest.update(index.to_bytes(8, "little") + len(blob).to_bytes(8, "little"))
    digest.update(blob)


# --- the cache object --------------------------------------------------------


class AnalysisCache:
    """Explicit, disposable cache in one directory; pass it to analyze_capture.

    Nothing is created until the first successful store. A directory that is a
    symlink, or has one in its resolved path, disables the cache for this
    object; the analysis then simply runs uncached.
    """

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(os.path.abspath(directory))
        self.stats = CacheStats()

    # Public entry point used by analyze_capture.
    def prepare(
        self,
        path: str | Path,
        *,
        composite: bool,
        session_policy: PolicyMode = "auto",
        allow_experimental_session_mode: bool = False,
    ) -> PreparedIntermediates:
        request = _Request(Path(path), bool(composite), session_policy, bool(allow_experimental_session_mode))
        self.stats.last_reason = None
        try:
            loaded = self._load(request)
        except Exception as error:  # any cache fault means recompute
            self._note_rejected(f"{type(error).__name__}: {error}")
            loaded = None
        if loaded is not None:
            self.stats.hits += 1
            self.stats.last_outcome = "hit"
            self.stats.last_reason = None
            return loaded

        self.stats.misses += 1
        self.stats.last_outcome = "miss"
        prepared, digest = _compute(request)
        if prepared.capture is None:
            self.stats.unstable_sources += 1
            self.stats.last_reason = "source changed while reading; not stored"
            return prepared
        try:
            self._store(request, prepared, digest)
        except Exception as error:  # a failed write never loses the analysis
            self.stats.write_failures += 1
            self.stats.last_reason = f"not stored: {type(error).__name__}: {error}"
        else:
            self.stats.stores += 1
        return prepared

    def _note_rejected(self, reason: str) -> None:
        self.stats.rejected_entries += 1
        self.stats.last_reason = reason

    def _checked_directory(self, *, create: bool) -> Path | None:
        directory = self.directory
        if os.path.realpath(directory) != str(directory):
            raise CacheEntryError("cache directory must be a resolved real directory, not a symlink")
        if create:
            os.makedirs(directory, mode=0o700, exist_ok=True)
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(info.st_mode) or os.path.realpath(directory) != str(directory):
            raise CacheEntryError("cache directory must be a resolved real directory, not a symlink")
        return directory

    # --- reading ----------------------------------------------------------

    def _load(self, request: _Request) -> PreparedIntermediates | None:
        directory = self._checked_directory(create=False)
        if directory is None:
            self.stats.last_reason = "no cache directory yet"
            return None
        entry = directory / _entry_name(request)
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
            descriptor = os.open(entry, flags)
        except FileNotFoundError:
            self.stats.last_reason = "no entry"
            return None
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise CacheEntryError("entry is not a regular file")
            if info.st_size > MAX_ENTRY_BYTES:
                raise CacheEntryError("entry exceeds the size bound")
            with os.fdopen(descriptor, "rb", closefd=False) as file:
                image = file.read(MAX_ENTRY_BYTES + 1)
            if len(image) != info.st_size:
                raise CacheEntryError("entry changed while reading")
            connection = sqlite3.connect(":memory:")
            try:
                connection.deserialize(image)
                del image
                connection.execute("PRAGMA query_only = ON")
                connection.execute("PRAGMA trusted_schema = OFF")
                loaded = self._read_entry(connection, request)
            finally:
                connection.close()
            if loaded is not None:
                _mark_used(descriptor)
            return loaded
        finally:
            os.close(descriptor)

    def _read_entry(self, connection: sqlite3.Connection, request: _Request) -> PreparedIntermediates | None:
        schema = tuple(connection.execute(
            "SELECT name, sql FROM sqlite_master ORDER BY name"
        ).fetchall())
        if schema != _SCHEMA:
            raise CacheEntryError("entry schema is not recognised")
        rows = connection.execute(
            "SELECT format, meta, row_count, chunk_count, content_sha256 FROM entry WHERE id = 1"
        ).fetchall()
        if len(rows) != 1:
            raise CacheEntryError("entry header is missing")
        entry_format, meta_bytes, row_count, chunk_count, content_sha256 = rows[0]
        if (
            entry_format != ENTRY_FORMAT
            or type(meta_bytes) is not bytes
            or len(meta_bytes) > MAX_META_BYTES
            or type(row_count) is not int
            or not 0 <= row_count <= MAX_ROWS
            or type(chunk_count) is not int
            or chunk_count != -(-row_count // CHUNK_ROWS)
            or type(content_sha256) is not str
        ):
            raise CacheEntryError("entry header is malformed")
        meta = json.loads(meta_bytes)
        if type(meta) is not dict or set(meta) != {"key", "source_size", "rows", "composite_rows", "session", "composite"}:
            raise CacheEntryError("entry metadata is malformed")
        stored_key = meta["key"]
        expected = _key(request, None)
        if type(stored_key) is not dict or {k: v for k, v in stored_key.items() if k != "source_sha256"} != {
            k: v for k, v in expected.items() if k != "source_sha256"
        } or set(stored_key) != set(expected):
            self.stats.last_reason = "entry built for another version or request"
            return None
        if meta["rows"] != row_count:
            raise CacheEntryError("entry row counts disagree")
        composite_rows = meta["composite_rows"]
        if request.composite != (composite_rows is not None):
            raise CacheEntryError("entry mode disagrees with its key")
        if composite_rows is not None and (type(composite_rows) is not int or not 0 <= composite_rows <= row_count):
            raise CacheEntryError("entry composite row count is malformed")
        if type(meta["source_size"]) is not int:
            raise CacheEntryError("entry source size is malformed")

        # Cheap reject before hashing: a different size cannot be the same file.
        if os.stat(request.source).st_size != meta["source_size"]:
            self.stats.last_reason = "source size differs from entry"
            return None
        digest = digest_capture(request.source)
        if not digest.stable:
            self.stats.unstable_sources += 1
            self.stats.last_reason = "source changed while verifying"
            return None
        if digest.hexdigest() != stored_key["source_sha256"] or digest.size_bytes != meta["source_size"]:
            self.stats.last_reason = "source hash differs from entry"
            return None

        content = _content_digest(meta_bytes)
        samples: list[NormalizedSample] = []
        groups: list[tuple[Motion | None, MotionEx | None]] = []
        expected_index = 0
        for index, blob in connection.execute("SELECT idx, data FROM chunk ORDER BY idx"):
            if index != expected_index or type(blob) is not bytes or len(blob) > MAX_CHUNK_BYTES:
                raise CacheEntryError("entry chunks are missing, duplicated or oversized")
            _frame_chunk(content, index, blob)
            expected_index += 1
        if expected_index != chunk_count:
            raise CacheEntryError("entry chunk count disagrees")
        if content.hexdigest() != content_sha256:
            raise CacheEntryError("entry content hash mismatch")
        for index, blob in connection.execute("SELECT idx, data FROM chunk ORDER BY idx"):
            start = index * CHUNK_ROWS
            count = min(CHUNK_ROWS, row_count - start)
            with_motion = max(0, min(count, (composite_rows or 0) - start))
            chunk_samples, chunk_groups = _decode_chunk(blob, count, with_motion)
            samples.extend(chunk_samples)
            groups.extend(chunk_groups)
        if len(samples) != row_count:
            raise CacheEntryError("entry rows are incomplete")
        rows_tuple = tuple(samples)
        del samples
        decoder = _Decoder(rows_tuple)
        session = decoder.value(meta["session"])
        if type(session) is not PreparedSession:
            raise CacheEntryError("entry does not hold a prepared session")
        _recheck_policy(session, request)

        composite = None
        if composite_rows is not None:
            stored = meta["composite"]
            if type(stored) is not dict or set(stored) != {"stats", "coverage", "schema_version"}:
                raise CacheEntryError("entry composite metadata is malformed")
            stats = decoder.value(stored["stats"])
            coverage = decoder.value(stored["coverage"])
            if type(stats) is not NormalizationStats or type(coverage) is not composite_motion.CompositeCoverage:
                raise CacheEntryError("entry composite metadata has the wrong types")
            if stored["schema_version"] != COMPOSITE_NORMALIZATION_SCHEMA_VERSION:
                raise CacheEntryError("entry composite schema mismatch")
            core = rows_tuple[:composite_rows]
            composite = CompositeNormalizationResult(
                NormalizationResult(core, stats),
                tuple(CompositeSample(sample, first, second) for sample, (first, second) in zip(core, groups)),
                coverage,
                stored["schema_version"],
            )
        elif meta["composite"] is not None:
            raise CacheEntryError("core entry holds composite metadata")
        assert digest.header is not None
        capture = CaptureMetadata(
            basename=request.source.name,
            size_bytes=digest.size_bytes,
            sha256=digest.hexdigest(),
            created_unix_ns=digest.header.created_unix_ns,
        )
        return PreparedIntermediates(composite, session, capture)

    # --- writing ----------------------------------------------------------

    def _store(self, request: _Request, prepared: PreparedIntermediates, digest: CaptureDigest) -> None:
        directory = self._checked_directory(create=True)
        assert directory is not None
        composite = prepared.composite
        rows: list[NormalizedSample] = []
        groups: list[tuple[Motion | None, MotionEx | None]] = []
        if composite is not None:
            if len(composite.core.samples) != len(composite.samples) or any(
                sample is not row.core for sample, row in zip(composite.core.samples, composite.samples)
            ):
                raise CacheEncodeError("composite rows do not share core sample objects")
            rows.extend(composite.core.samples)
            groups.extend((row.motion, row.motion_ex) for row in composite.samples)
        if len(rows) != len({id(sample) for sample in rows}):
            raise CacheEncodeError("composite core rows repeat one sample object")
        composite_rows = None if composite is None else len(groups)
        encoder = _Encoder(rows, {id(sample): position for position, sample in enumerate(rows)})
        meta_document = {
            "key": _key(request, digest.hexdigest()),
            "source_size": digest.size_bytes,
            "rows": 0,
            "composite_rows": composite_rows,
            "session": encoder.value(prepared.session),
            "composite": None if composite is None else {
                "stats": encoder.value(composite.core.stats),
                "coverage": encoder.value(composite.coverage),
                "schema_version": composite.schema_version,
            },
        }
        meta_document["rows"] = len(rows)
        # Rows referenced only by the session (core mode, or extras) carry no motion.
        groups.extend([(None, None)] * (len(rows) - len(groups)))
        if len(rows) > MAX_ROWS:
            raise CacheEncodeError("too many rows to store")
        meta = json.dumps(meta_document, separators=(",", ":"), allow_nan=True).encode()
        if len(meta) > MAX_META_BYTES:
            raise CacheEncodeError("metadata exceeds the size bound")

        self._remove_stale_temporaries(directory)
        descriptor, temporary_name = tempfile.mkstemp(prefix=_TEMPORARY_PREFIX, suffix=".sqlite3", dir=directory)
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            connection = sqlite3.connect(temporary, isolation_level=None)
            try:
                connection.execute("PRAGMA journal_mode = OFF")
                connection.execute("PRAGMA synchronous = OFF")
                for _name, sql in _SCHEMA:
                    connection.execute(sql)
                connection.execute("BEGIN")
                content = _content_digest(meta)
                chunk_count = 0
                for start in range(0, len(rows), CHUNK_ROWS):
                    blob = _encode_chunk(rows[start:start + CHUNK_ROWS], groups[start:start + CHUNK_ROWS])
                    if len(blob) > MAX_CHUNK_BYTES:
                        raise CacheEncodeError("chunk exceeds the size bound")
                    _frame_chunk(content, chunk_count, blob)
                    connection.execute("INSERT INTO chunk(idx, data) VALUES (?, ?)", (chunk_count, blob))
                    chunk_count += 1
                connection.execute(
                    "INSERT INTO entry(id, format, meta, row_count, chunk_count, content_sha256) "
                    "VALUES (1, ?, ?, ?, ?, ?)",
                    (ENTRY_FORMAT, meta, len(rows), chunk_count, content.hexdigest()),
                )
                connection.execute("COMMIT")
            finally:
                connection.close()
            with temporary.open("rb+") as file:
                os.fsync(file.fileno())
            if os.path.getsize(temporary) > MAX_ENTRY_BYTES:
                raise CacheEncodeError("entry exceeds the size bound")
            os.replace(temporary, directory / _entry_name(request))
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        _fsync_directory(directory)
        self._prune(directory)

    def _remove_stale_temporaries(self, directory: Path) -> None:
        cutoff = time.time() - STALE_TEMPORARY_SECONDS
        for item in directory.iterdir():
            if item.name.startswith(_TEMPORARY_PREFIX):
                try:
                    info = item.lstat()
                    if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                        item.unlink()
                except OSError:
                    pass

    def _prune(self, directory: Path) -> None:
        # A verified hit refreshes its entry's modification time (_mark_used), so
        # this keeps the most recently used entries, not the most recently written.
        entries = []
        for item in directory.iterdir():
            if _ENTRY_NAME.match(item.name):
                try:
                    info = item.lstat()
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    entries.append((info.st_mtime_ns, item.name, item))
        entries.sort(reverse=True)
        for _mtime, _name, item in entries[MAX_ENTRIES:]:
            try:
                item.unlink()
            except OSError:
                pass


def _fsync_directory(directory: Path) -> None:
    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _mark_used(descriptor: int) -> None:
    """Record a verified hit as the entry's last use, for least-recently-used pruning."""
    try:
        os.utime(descriptor)
    except OSError:
        pass  # Only eviction order depends on it; never fail a hit for it.


# --- maintenance (the local app's Settings page) ---------------------------------

@dataclass(frozen=True)
class CacheSummary:
    """Read-only view of a cache directory: entries and bytes of the cache's own files."""

    state: str  # "empty", "ok", "incomplete" or "unreadable"
    entries: int = 0
    files: int = 0
    size_bytes: int = 0


@dataclass(frozen=True)
class ClearOutcome:
    removed: int = 0
    freed_bytes: int = 0
    skipped: int = 0  # cache-named items that are not regular files (e.g. symlinks): left alone


def _own_file(name: str) -> bool:
    """Names only this cache writes: entries and its temporary files."""
    return bool(_ENTRY_NAME.match(name)) or (name.startswith(_TEMPORARY_PREFIX) and name.endswith(".sqlite3"))


def _open_real_directory(directory: str | Path) -> int | None:
    """A descriptor for a resolved real directory, None if absent; refuses symlinks."""
    path = os.path.abspath(directory)
    if os.path.realpath(path) != path:
        raise CacheEntryError("cache directory must be a resolved real directory, not a symlink")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_DIRECTORY", 0)
                             | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return None
    except OSError as error:
        raise CacheEntryError("cache directory is not a readable real directory") from error
    if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise CacheEntryError("cache directory is not a directory")
    return descriptor


def summarize_directory(directory: str | Path) -> CacheSummary:
    """Count this cache's entries and bytes without following links or reading entries."""
    try:
        descriptor = _open_real_directory(directory)
    except (CacheEntryError, OSError):
        return CacheSummary("unreadable")
    if descriptor is None:
        return CacheSummary("empty")
    entries = files = size = 0
    complete = True
    try:
        with os.scandir(descriptor) as items:
            for item in items:
                if not _own_file(item.name):
                    continue
                try:
                    info = item.stat(follow_symlinks=False)
                except OSError:
                    complete = False
                    continue
                if stat.S_ISREG(info.st_mode):
                    files += 1
                    size += info.st_size
                    entries += bool(_ENTRY_NAME.match(item.name))
    except OSError:
        return CacheSummary("unreadable")
    finally:
        os.close(descriptor)
    state = "incomplete" if not complete else "ok" if files else "empty"
    return CacheSummary(state, entries, files, size)


def clear_directory(directory: str | Path) -> ClearOutcome:
    """Delete this cache's entries and temporary files in one real directory.

    Only regular files with the cache's own names are removed, through a
    descriptor of the directory, so nothing outside it (and nothing a symlink
    points to) is touched. Other files and subdirectories are left alone. A
    symlinked or unreadable directory raises CacheEntryError; an absent one is
    simply empty. The caller must make sure no analysis uses the cache meanwhile.
    """
    descriptor = _open_real_directory(directory)
    if descriptor is None:
        return ClearOutcome()
    removed = freed = skipped = 0
    try:
        with os.scandir(descriptor) as items:
            names = sorted(item.name for item in items if _own_file(item.name))
        for name in names:
            try:
                info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                skipped += 1
                continue
            try:
                os.unlink(name, dir_fd=descriptor)
            except FileNotFoundError:
                continue
            removed += 1
            freed += info.st_size
        try:
            os.fsync(descriptor)
        except OSError:
            pass  # The removals happened; durability of the directory listing is best effort.
    finally:
        os.close(descriptor)
    return ClearOutcome(removed, freed, skipped)


def _recheck_policy(session: PreparedSession, request: _Request) -> None:
    """A hit grants nothing: the requested policy must allow the stored one."""
    stored = session.policy
    if stored is None:
        raise CacheEntryError("entry has no policy selection")
    active = select_session_policy(
        stored.session_type, request.session_policy, allow_experimental=request.allow_experimental,
    )
    if (active.name, active.status, active.method_version) != (stored.name, stored.status, stored.method_version):
        raise CacheEntryError("stored policy is not the policy this request selects")


def _compute(request: _Request) -> tuple[PreparedIntermediates, CaptureDigest]:
    """The uncached computation, reading through hashing streams."""
    first = CaptureDigest()
    records = iter_capture_digest(request.source, first)
    composite = None
    if request.composite:
        composite = normalize_composite_capture(request.source, records=records)
        normalized = composite.core
    else:
        normalized = normalize_capture(request.source, records=records)
    second = CaptureDigest()
    session = prepare_session(
        request.source,
        normalized=normalized,
        session_policy=request.session_policy,
        allow_experimental_session_mode=request.allow_experimental,
        context_records=iter_capture_digest(request.source, second),
    )
    capture = None
    if (
        first.stable
        and second.stable
        and first.stat_before == second.stat_after
        and first.hexdigest() == second.hexdigest()
        and first.header is not None
    ):
        capture = CaptureMetadata(
            basename=request.source.name,
            size_bytes=first.size_bytes,
            sha256=first.hexdigest(),
            created_unix_ns=first.header.created_unix_ns,
        )
    return PreparedIntermediates(composite, session, capture), first
