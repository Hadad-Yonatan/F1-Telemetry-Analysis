"""Losslessly record incoming F1 UDP datagrams before attempting decoding."""

from __future__ import annotations

import argparse
import copy
import math
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Callable, Literal, Sequence

from f1_telemetry.capture_format import CaptureWriter
from f1_telemetry.probe import (
    DEFAULT_CONNECTION_TIMEOUT_SECONDS,
    DEFAULT_HOST,
    DEFAULT_PORT,
    ProbeStats,
    MAX_PREFLIGHT_BYTES,
    MAX_PREFLIGHT_DATAGRAMS,
    RECEIVE_POLL_SECONDS,
    UdpBindError,
    check_connection,
    packet_count_summary,
    bind_udp_socket,
    print_connection_diagnostics,
    print_final_report,
)


def default_capture_path() -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path("data/captures") / f"f1-telemetry-{timestamp}.f1cap"


@dataclass(frozen=True)
class CaptureStatus:
    """An isolated status snapshot; mutating its stats cannot affect capture."""

    state: Literal["waiting", "connected", "recording", "stopping", "saved"]
    stats: ProbeStats
    records_written: int
    elapsed_seconds: float
    remaining_seconds: float | None = None


@dataclass(frozen=True)
class CaptureOutcome:
    status: Literal["saved", "cancelled", "timed_out", "buffer_full"]
    stats: ProbeStats
    output_path: Path | None
    observer_error_count: int = 0


class CaptureServiceError(OSError):
    """Catchable receiver/storage failure; an existing partial file is retained."""

    def __init__(self, code: Literal["bind_failed", "io_failed"], message: str,
                 stats: ProbeStats, output_path: Path | None) -> None:
        super().__init__(message)
        self.code = code
        self.stats = stats
        self.output_path = output_path


def record_capture(
    output_path: Path,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    sync_interval: float = 1.0,
    connection_timeout: float = DEFAULT_CONNECTION_TIMEOUT_SECONDS,
    stop_event: Event | None = None,
    on_status: Callable[[CaptureStatus], None] | None = None,
    max_preflight_bytes: int = MAX_PREFLIGHT_BYTES,
    max_preflight_datagrams: int = MAX_PREFLIGHT_DATAGRAMS,
) -> CaptureOutcome:
    """Preserve datagrams until stopped, with no terminal output or process exit.

    Ordinary observer exceptions are counted and ignored. Callbacks must return
    promptly; they receive copies, not live diagnostic state. A stop before
    creation returns cancelled; after creation it closes and returns saved.
    Storage errors never emit saved, and leave evidence on disk untouched.
    """
    output_path = Path(output_path)
    if output_path.exists() or output_path.is_symlink():
        raise FileExistsError(output_path)
    if not math.isfinite(sync_interval) or sync_interval < 0:
        raise ValueError("sync_interval must be nonnegative and finite")
    if not math.isfinite(connection_timeout) or connection_timeout < 0:
        raise ValueError("connection_timeout must be nonnegative and finite")
    if max_preflight_bytes < 0 or max_preflight_datagrams < 1:
        raise ValueError("invalid preflight buffer limits")
    stop = stop_event if stop_event is not None else Event()
    stats = ProbeStats()
    started = time.monotonic()
    capture_started_unix_ns = time.time_ns()
    observer_errors = 0
    records_written = 0
    created = False

    def notify(state, remaining=None):
        nonlocal observer_errors
        if on_status is not None:
            snapshot = CaptureStatus(state, copy.deepcopy(stats), records_written,
                                     time.monotonic() - started, remaining)
            try:
                on_status(snapshot)
            except Exception:
                observer_errors += 1

    def outcome(status):
        return CaptureOutcome(status, stats, output_path if created else None, observer_errors)

    if stop.is_set():
        return outcome("cancelled")
    try:
        with bind_udp_socket(host, port) as udp_socket:
            if connection_timeout > 0:
                notify("waiting", connection_timeout)

                def progress(current, remaining):
                    nonlocal stats
                    stats = current
                    notify("waiting", remaining)

                connection = check_connection(
                    udp_socket, timeout=connection_timeout, buffer_datagrams=True,
                    stop_event=stop, on_progress=progress,
                    max_buffer_bytes=max_preflight_bytes,
                    max_buffer_datagrams=max_preflight_datagrams,
                )
                stats = connection.stats
                observer_errors += connection.observer_error_count
                if not connection.connected:
                    return outcome("cancelled" if connection.status == "interrupted"
                                   else connection.status)
                buffered_datagrams = connection.buffered_datagrams
                notify("connected")
            else:
                buffered_datagrams = ()
            if stop.is_set():
                return outcome("cancelled")

            udp_socket.settimeout(RECEIVE_POLL_SECONDS)
            with CaptureWriter(output_path, sync_interval=sync_interval,
                               created_unix_ns=capture_started_unix_ns) as writer:
                created = True
                for datagram in buffered_datagrams:
                    writer.write_datagram(datagram.payload, datagram.sender,
                                          captured_unix_ns=datagram.captured_unix_ns)
                records_written = writer.records_written
                notify("recording")
                next_status = time.monotonic() + RECEIVE_POLL_SECONDS
                while not stop.is_set():
                    try:
                        payload, sender = udp_socket.recvfrom(65_535)
                    except socket.timeout:
                        pass
                    except KeyboardInterrupt:
                        # Only a receive boundary is safe to treat as a normal
                        # stop. Interrupted writes/flushes must never be saved.
                        stop.set()
                    else:
                        # Preserve exact bytes before inspecting their header.
                        writer.write_datagram(payload, sender)
                        records_written = writer.records_written
                        stats.observe(payload, sender)
                    now = time.monotonic()
                    if now >= next_status:
                        notify("recording")
                        next_status = now + RECEIVE_POLL_SECONDS
                notify("stopping")
    except FileExistsError as error:
        if (not created and error.filename is not None
                and Path(error.filename) == output_path):
            raise
        raise CaptureServiceError("io_failed", str(error), stats,
                                  output_path if created else None) from error
    except UdpBindError as error:
        raise CaptureServiceError("bind_failed", str(error), stats, None) from error
    except OSError as error:
        raise CaptureServiceError("io_failed", str(error), stats,
                                  output_path if output_path.exists() else None) from error
    notify("saved")
    return outcome("saved")


def run_capture(
    output_path: Path,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    sync_interval: float = 1.0,
    connection_timeout: float = DEFAULT_CONNECTION_TIMEOUT_SECONDS,
) -> ProbeStats:
    """Command-line adapter retaining Control+C and connection diagnostics."""
    if output_path.exists() or output_path.is_symlink():
        raise FileExistsError(output_path)
    if connection_timeout > 0:
        print(f"Testing F1 25 telemetry on UDP {host}:{port} for up to "
              f"{connection_timeout:g} seconds before recording...")
        print("The car must already be on track. Press Control+C to cancel.\n")
    recording_announced = False

    def display(status: CaptureStatus) -> None:
        nonlocal recording_announced
        if status.state == "waiting" and status.remaining_seconds != connection_timeout:
            print(f"Still waiting: {status.remaining_seconds:.0f}s remaining | "
                  f"{packet_count_summary(status.stats)}", flush=True)
        elif status.state == "connected":
            print("Connection verified: Lap Data and Car Telemetry received.")
        elif status.state == "recording" and not recording_announced:
            print(f"Recording UDP {host}:{port} to {output_path}...")
            print("Press Control+C to stop safely.\n")
            recording_announced = True

    try:
        result = record_capture(output_path, host=host, port=port,
                                sync_interval=sync_interval,
                                connection_timeout=connection_timeout, on_status=display)
    except CaptureServiceError as error:
        raise SystemExit(str(error)) from error
    if result.status == "cancelled":
        print("\nConnection test cancelled; no capture was created.")
        raise SystemExit(130)
    if result.status != "saved":
        print_final_report(result.stats)
        if result.status == "buffer_full":
            print("Connection test failed: preflight buffer limit reached.")
        else:
            print_connection_diagnostics(result.stats, host, port)
        print("No capture was created.")
        raise SystemExit(1)
    print(f"\nCapture saved safely: {output_path}")
    print_final_report(result.stats)
    return result.stats


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Losslessly record F1 UDP datagrams to an F1CAP file."
    )
    parser.add_argument(
        "output",
        nargs="?",
        type=Path,
        default=None,
        help="new .f1cap file (default: timestamped file under data/captures)",
    )
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--sync-interval",
        type=float,
        default=1.0,
        help="seconds between durable disk flushes (default: 1)",
    )
    parser.add_argument(
        "--connection-timeout",
        type=float,
        default=DEFAULT_CONNECTION_TIMEOUT_SECONDS,
        help=(
            "seconds to verify F1 25 telemetry before creating the capture; "
            "0 disables the test (default: 15)"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if not 1 <= args.port <= 65_535:
        raise SystemExit("--port must be between 1 and 65535")
    if args.sync_interval < 0:
        raise SystemExit("--sync-interval cannot be negative")
    if args.connection_timeout < 0:
        raise SystemExit("--connection-timeout cannot be negative")

    output = default_capture_path() if args.output is None else args.output
    try:
        run_capture(
            output,
            host=args.host,
            port=args.port,
            sync_interval=args.sync_interval,
            connection_timeout=args.connection_timeout,
        )
    except FileExistsError:
        raise SystemExit(f"Refusing to overwrite existing capture: {output}") from None


if __name__ == "__main__":
    main()
