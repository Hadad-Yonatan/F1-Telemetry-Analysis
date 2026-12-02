"""Read-only discovery and bounded inspection of managed raw captures.

This module does not decide lap eligibility, persist metadata, or own jobs.
Callers must exclude active recordings and hold the app's operation lease
throughout an inspection. Results describe the bytes observed by that scan.
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import BinaryIO, Callable, Literal

from f1.packets import PacketHeader

from f1_telemetry.capture_format import (
    CaptureFormatError, TruncatedCaptureError, UnsupportedCaptureVersionError,
    iter_capture_records, read_capture_header,
)
from f1_telemetry.decode import (
    F1_25_GAME_YEAR, F1_25_PACKET_FORMAT, PACKET_VERSION, PacketDecodeError,
    decode_car_telemetry, decode_lap_data, decode_session_data, decode_session_history,
)
from f1_telemetry.session_policy import session_mode


_SESSION_DECODERS = {
    1: decode_session_data, 2: decode_lap_data,
    6: decode_car_telemetry, 11: decode_session_history,
}


class InventoryPathError(ValueError):
    """A requested source is not a safe direct file in the managed root."""


@dataclass(frozen=True, slots=True)
class CaptureCandidate:
    basename: str
    size_bytes: int
    modified_unix_ns: str
    verification: Literal["unverified"] = "unverified"


@dataclass(frozen=True, slots=True)
class InspectionProgress:
    records_read: int
    bytes_read: int
    source_size_bytes: int


@dataclass(frozen=True, slots=True)
class CaptureInspection:
    basename: str
    status: Literal["verified", "invalid", "unsupported", "cancelled", "changed"]
    reason: str | None
    source_sha256: str | None
    source_size_bytes: int
    records_read: int
    payload_bytes: int
    created_unix_ns: str | None
    observed_duration_ns: str | None
    session_uid: str | None
    track_id: int | None
    track_length_m: int | None
    session_type: int | None
    session_mode: str | None
    support: str
    malformed_datagrams: int
    unsupported_headers: int
    session_decode_errors: int
    core_decode_errors: int
    non_session_evidence_packets: int
    session_count_lower_bound: int
    observer_error_count: int


def _basename(value: str) -> str:
    if (not isinstance(value, str) or not value or value in (".", "..")
            or any(character in value for character in ("/", "\\", "\x00"))
            or Path(value).suffix.lower() != ".f1cap"):
        raise InventoryPathError("Expected a direct .f1cap basename.")
    return value


def _open_root(root: str | Path) -> tuple[Path, int]:
    """Walk every directory component without following any symlinks."""
    path = Path(root).absolute()
    if ".." in path.parts:
        raise InventoryPathError("The capture root must not contain parent traversal.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            next_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return path, fd
    except OSError as error:
        os.close(fd)
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise InventoryPathError("The capture root must contain only real directories.") from error
        raise


def _root_unchanged(path: Path, expected: os.stat_result) -> bool:
    try:
        _, fd = _open_root(path)
        try:
            current = os.fstat(fd)
            return (current.st_dev, current.st_ino) == (expected.st_dev, expected.st_ino)
        finally:
            os.close(fd)
    except (OSError, InventoryPathError):
        return False


def discover_captures(
    root: str | Path, *, excluded_basenames: frozenset[str] = frozenset(),
) -> tuple[CaptureCandidate, ...]:
    """Enumerate direct regular capture files without reading their contents.

    Exclusions are checked before file stat, so active captures are not
    inspected. Symlinks, directories and nonregular files are omitted.
    Stat hints never establish successful verification or cache identity.
    """
    path, fd = _open_root(root)
    try:
        identity = os.fstat(fd)
        candidates = []
        with os.scandir(fd) as entries:
            for entry in entries:
                if entry.name in excluded_basenames:
                    continue
                try:
                    _basename(entry.name)
                except InventoryPathError:
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    candidates.append(CaptureCandidate(entry.name, info.st_size, str(info.st_mtime_ns)))
        if not _root_unchanged(path, identity):
            raise InventoryPathError("The capture directory changed during discovery.")
        return tuple(sorted(candidates, key=lambda item: item.basename))
    finally:
        os.close(fd)


class _Cancelled(Exception):
    pass


class _HashingReader:
    """Bound reads to the source size observed when the descriptor opened."""

    def __init__(self, file: BinaryIO, size: int, stop: Event) -> None:
        self.file, self.size, self.stop = file, size, stop
        self.offset = 0
        self.digest = hashlib.sha256()

    def read(self, amount: int) -> bytes:
        if self.stop.is_set():
            raise _Cancelled
        raw = self.file.read(min(amount, max(0, self.size - self.offset)))
        self.offset += len(raw)
        self.digest.update(raw)
        return raw

    def tell(self) -> int:
        return self.offset


def _file_identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def inspect_capture(
    root: str | Path,
    basename: str,
    *,
    excluded_basenames: frozenset[str] = frozenset(),
    stop_event: Event | None = None,
    on_progress: Callable[[InspectionProgress], None] | None = None,
) -> CaptureInspection:
    """Validate and inspect one capture, without writing or repairing it.

    Malformed raw files return an unsuccessful result. Unsafe/missing paths
    and storage read errors raise catchable exceptions. Ordinary observer
    exceptions are counted and ignored; observers must return promptly.
    A verified result establishes framing and CRC only, never eligible laps.
    """
    basename = _basename(basename)
    if basename in excluded_basenames:
        raise InventoryPathError("An active or excluded capture cannot be inspected.")
    path, root_fd = _open_root(root)
    source_fd = None
    try:
        root_identity = os.fstat(root_fd)
        try:
            source_fd = os.open(basename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise InventoryPathError("Capture symlinks are not supported.") from error
            raise
        original = os.fstat(source_fd)
        if not stat.S_ISREG(original.st_mode):
            raise InventoryPathError("The capture must be a regular file.")
        with os.fdopen(source_fd, "rb") as file:
            source_fd = None
            stop = stop_event if stop_event is not None else Event()
            reader = _HashingReader(file, original.st_size, stop)
            records = payload_bytes = malformed = unsupported = decode_errors = observer_errors = 0
            core_decode_errors = non_session_evidence_packets = 0
            first_uid = None
            multiple_sessions = False
            session = None
            conflict = False
            earliest = latest = created = None
            status, reason = "verified", None

            def progress() -> None:
                nonlocal observer_errors
                if on_progress is not None:
                    try:
                        on_progress(InspectionProgress(records, reader.tell(), original.st_size))
                    except Exception:
                        observer_errors += 1

            progress()
            try:
                created = read_capture_header(reader).created_unix_ns
                for record in iter_capture_records(reader):
                    records += 1
                    payload_bytes += len(record.payload)
                    timestamp = record.captured_unix_ns
                    earliest = timestamp if earliest is None else min(earliest, timestamp)
                    latest = timestamp if latest is None else max(latest, timestamp)
                    if len(record.payload) < PacketHeader.size():
                        malformed += 1
                    else:
                        header = PacketHeader.unpack(record.payload)
                        if (header.packet_format != F1_25_PACKET_FORMAT
                                or header.game_year != F1_25_GAME_YEAR
                                or header.packet_version != PACKET_VERSION
                                or header.packet_id > 15 or header.player_car_index >= 22):
                            unsupported += 1
                        else:
                            decoder = _SESSION_DECODERS.get(header.packet_id)
                            if decoder is None:
                                # Events can precede a session (including UID 0).
                                # Optional/header-only evidence must not invent
                                # another playable analysis session.
                                non_session_evidence_packets += 1
                            else:
                                try:
                                    decoded = decoder(record.payload)
                                    if header.packet_id == 1 and (decoded.track_id < 0 or decoded.track_length <= 0):
                                        raise PacketDecodeError("Invalid track metadata")
                                except PacketDecodeError:
                                    if header.packet_id == 1:
                                        decode_errors += 1
                                    else:
                                        core_decode_errors += 1
                                else:
                                    uid = decoded.identity.session_uid
                                    if first_uid is None:
                                        first_uid = uid
                                    elif uid != first_uid:
                                        multiple_sessions = True
                                    if header.packet_id == 1:
                                        value = (decoded.track_id, decoded.track_length, decoded.session_type)
                                        if session is None:
                                            session = value
                                        elif value != session:
                                            conflict = True
                    if records % 256 == 0:
                        progress()
                progress()
                if stop.is_set():
                    raise _Cancelled
            except _Cancelled:
                status, reason = "cancelled", "cancelled"
            except UnsupportedCaptureVersionError:
                status, reason = "unsupported", "unsupported_capture_version"
            except TruncatedCaptureError:
                status, reason = "invalid", "truncated_capture"
            except CaptureFormatError:
                status, reason = "invalid", "invalid_framing_or_checksum"

            try:
                current = os.stat(basename, dir_fd=root_fd, follow_symlinks=False)
                unchanged = (_file_identity(os.fstat(file.fileno())) == _file_identity(original)
                             and _file_identity(current) == _file_identity(original)
                             and _root_unchanged(path, root_identity))
            except (OSError, InventoryPathError):
                unchanged = False
            if not unchanged:
                status, reason = "changed", "source_changed"

            support = "unknown"
            if status != "verified":
                support = "unverified"
            elif multiple_sessions:
                support = "multiple_sessions"
            elif unsupported:
                support = "unsupported_packet_contract"
            elif conflict:
                support = "conflicting_session_metadata"
            elif decode_errors:
                support = "invalid_session_metadata"
            elif core_decode_errors:
                support = "invalid_packet_evidence"
            elif session is not None:
                support = "time_trial" if session_mode(session[2]) == "time-trial" else "unsupported_session_mode"
            has_metadata = status == "verified" and not (
                multiple_sessions or unsupported or conflict or decode_errors or core_decode_errors
            )
            metadata = session if has_metadata else None
            return CaptureInspection(
                basename=basename, status=status, reason=reason,
                source_sha256=reader.digest.hexdigest() if status == "verified" else None,
                source_size_bytes=original.st_size, records_read=records, payload_bytes=payload_bytes,
                created_unix_ns=str(created) if status == "verified" and created is not None else None,
                observed_duration_ns=str(latest - earliest) if status == "verified" and earliest is not None else None,
                session_uid=str(first_uid) if has_metadata and first_uid is not None else None,
                track_id=metadata[0] if metadata else None, track_length_m=metadata[1] if metadata else None,
                session_type=metadata[2] if metadata else None,
                session_mode=session_mode(metadata[2]) if metadata else None, support=support,
                malformed_datagrams=malformed, unsupported_headers=unsupported,
                session_decode_errors=decode_errors,
                core_decode_errors=core_decode_errors,
                non_session_evidence_packets=non_session_evidence_packets,
                session_count_lower_bound=2 if multiple_sessions else int(first_uid is not None),
                observer_error_count=observer_errors,
            )
    finally:
        if source_fd is not None:
            os.close(source_fd)
        os.close(root_fd)
