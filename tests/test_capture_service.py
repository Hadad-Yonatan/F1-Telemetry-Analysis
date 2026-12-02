"""Production receiver and bounded preflight behavior for app callers."""

import io
import socket
import struct
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from f1_telemetry.capture import CaptureServiceError, record_capture, run_capture
from f1_telemetry.capture_format import CaptureWriter, TruncatedCaptureError, iter_capture
from f1_telemetry.probe import (
    MAX_DIAGNOSTIC_IDENTITIES, ProbeStats, UdpBindError, bind_udp_socket,
    check_connection, connection_ready, main as probe_main,
)
from tests.test_capture import FakeCaptureSocket, make_packet
from tests.test_probe import FakeClock, FakeSocket


class CaptureServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "service.f1cap"
        self.sender = ("192.0.2.10", 50000)

    def test_preset_stop_does_not_bind_or_create(self):
        stop = threading.Event()
        stop.set()
        with patch("f1_telemetry.capture.bind_udp_socket") as bind:
            result = record_capture(self.path, stop_event=stop)
        self.assertEqual(result.status, "cancelled")
        self.assertIsNone(result.output_path)
        bind.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_stop_after_connected_does_not_create_file(self):
        stop = threading.Event()
        udp = FakeCaptureSocket([(make_packet(2), self.sender), (make_packet(6), self.sender)])
        def observe(status):
            if status.state == "connected":
                stop.set()
        with patch("f1_telemetry.capture.bind_udp_socket", return_value=udp):
            result = record_capture(self.path, stop_event=stop, on_status=observe)
        self.assertEqual(result.status, "cancelled")
        self.assertFalse(self.path.exists())

    def test_observer_errors_do_not_interrupt_preservation_or_mutate_live_stats(self):
        stop = threading.Event()
        payloads = [b"short", make_packet(2), make_packet(6)]
        udp = FakeCaptureSocket([(packet, self.sender) for packet in payloads])
        statuses = []
        def observe(status):
            statuses.append(status.state)
            status.stats.packet_counts.clear()
            if status.state == "recording":
                stop.set()
            raise RuntimeError("broken observer")
        output = io.StringIO()
        with patch("f1_telemetry.capture.bind_udp_socket", return_value=udp), redirect_stdout(output):
            result = record_capture(self.path, stop_event=stop, on_status=observe)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(result.status, "saved")
        self.assertEqual(result.observer_error_count, len(statuses))
        self.assertEqual(result.stats.packet_counts, {2: 1, 6: 1})
        self.assertEqual([record.payload for record in iter_capture(self.path)], payloads)
        self.assertEqual(statuses[-2:], ["stopping", "saved"])

    def test_saved_observer_runs_only_after_successful_close(self):
        stop = threading.Event()
        closed = []
        original_close = CaptureWriter.close
        def close(writer):
            original_close(writer)
            closed.append(writer._file.closed)
        def observe(status):
            if status.state == "recording":
                stop.set()
            if status.state == "saved":
                self.assertEqual(closed, [True])
        with patch("f1_telemetry.capture.bind_udp_socket", return_value=FakeCaptureSocket([])), patch.object(CaptureWriter, "close", close):
            result = record_capture(self.path, connection_timeout=0, stop_event=stop, on_status=observe)
        self.assertEqual(result.status, "saved")
        self.assertEqual(result.observer_error_count, 0)

    def test_close_failure_never_reports_saved_even_when_observer_fails(self):
        stop = threading.Event()
        states = []
        original_sync = CaptureWriter.sync
        sync_calls = []
        def fail_final_sync(writer):
            sync_calls.append(1)
            if len(sync_calls) > 1:
                raise OSError("disk flush failed")
            original_sync(writer)
        def observe(status):
            states.append(status.state)
            if status.state == "recording":
                stop.set()
            raise RuntimeError("display failed")
        with patch("f1_telemetry.capture.bind_udp_socket", return_value=FakeCaptureSocket([])), patch.object(CaptureWriter, "sync", fail_final_sync):
            with self.assertRaises(CaptureServiceError) as raised:
                record_capture(self.path, connection_timeout=0, stop_event=stop, on_status=observe)
        self.assertEqual(raised.exception.code, "io_failed")
        self.assertEqual(raised.exception.output_path, self.path)
        self.assertNotIn("saved", states)
        self.assertTrue(self.path.exists())

    def test_interrupt_during_close_never_reports_saved(self):
        stop = threading.Event()
        states = []
        original_close = CaptureWriter.close
        def close(writer):
            original_close(writer)
            raise KeyboardInterrupt()
        def observe(status):
            states.append(status.state)
            if status.state == "recording":
                stop.set()
        with patch("f1_telemetry.capture.bind_udp_socket", return_value=FakeCaptureSocket([])), patch.object(CaptureWriter, "close", close):
            with self.assertRaises(KeyboardInterrupt):
                record_capture(self.path, connection_timeout=0, stop_event=stop, on_status=observe)
        self.assertNotIn("saved", states)

    def test_interrupt_during_partial_write_never_reports_saved(self):
        states = []
        udp = FakeCaptureSocket([(b"raw", self.sender)])
        def partial_write(writer, *_args, **_kwargs):
            writer._file.write(b"PKT1partial")
            raise KeyboardInterrupt()
        with patch("f1_telemetry.capture.bind_udp_socket", return_value=udp), patch.object(CaptureWriter, "write_datagram", partial_write):
            with self.assertRaises(KeyboardInterrupt):
                record_capture(self.path, connection_timeout=0,
                               on_status=lambda status: states.append(status.state))
        self.assertNotIn("saved", states)
        self.assertTrue(self.path.exists())
        with self.assertRaises(TruncatedCaptureError):
            list(iter_capture(self.path))

    def test_destination_created_after_initial_check_is_not_overwritten(self):
        def bind(*_args):
            self.path.write_bytes(b"concurrent capture")
            return FakeCaptureSocket([])
        with patch("f1_telemetry.capture.bind_udp_socket", side_effect=bind):
            with self.assertRaises(FileExistsError):
                record_capture(self.path, connection_timeout=0)
        self.assertEqual(self.path.read_bytes(), b"concurrent capture")

    def test_parent_directory_collision_is_structured_storage_error(self):
        parent = Path(self.temp.name) / "not-a-directory"
        parent.write_bytes(b"keep")
        with patch("f1_telemetry.capture.bind_udp_socket", return_value=FakeCaptureSocket([])):
            with self.assertRaises(CaptureServiceError) as raised:
                record_capture(parent / "capture.f1cap", connection_timeout=0)
        self.assertEqual(raised.exception.code, "io_failed")
        self.assertIsNone(raised.exception.output_path)
        self.assertEqual(parent.read_bytes(), b"keep")

    def test_write_failure_closes_file_and_never_reports_saved(self):
        states = []
        closed = []
        original_close = CaptureWriter.close
        def close(writer):
            original_close(writer)
            closed.append(writer._file.closed)
        udp = FakeCaptureSocket([(b"raw", self.sender)])
        with patch("f1_telemetry.capture.bind_udp_socket", return_value=udp), patch.object(CaptureWriter, "write_datagram", side_effect=OSError("full disk")), patch.object(CaptureWriter, "close", close):
            with self.assertRaises(CaptureServiceError):
                record_capture(self.path, connection_timeout=0, on_status=lambda status: states.append(status.state))
        self.assertEqual(closed, [True])
        self.assertNotIn("saved", states)

    def test_bind_failure_is_catchable_and_cli_still_exits(self):
        with patch("f1_telemetry.capture.bind_udp_socket", side_effect=UdpBindError("busy")):
            with self.assertRaises(CaptureServiceError) as raised:
                record_capture(self.path)
            self.assertEqual(raised.exception.code, "bind_failed")
            with redirect_stdout(io.StringIO()), self.assertRaisesRegex(SystemExit, "busy"):
                run_capture(self.path)
        self.assertFalse(self.path.exists())
        with patch("f1_telemetry.probe.bind_udp_socket", side_effect=UdpBindError("busy")):
            with self.assertRaisesRegex(SystemExit, "busy"):
                probe_main([])

    def test_preflight_payload_and_datagram_caps_leave_no_file(self):
        for kwargs, payloads in [
            ({"max_preflight_bytes": 7}, [make_packet(2), make_packet(6)]),
            ({"max_preflight_datagrams": 2}, [b"", b"", b""]),
        ]:
            with self.subTest(kwargs=kwargs):
                udp = FakeCaptureSocket([(payload, self.sender) for payload in payloads])
                with patch("f1_telemetry.capture.bind_udp_socket", return_value=udp):
                    result = record_capture(self.path, **kwargs)
                self.assertEqual(result.status, "buffer_full")
                self.assertFalse(self.path.exists())

    def test_exact_preflight_cap_can_connect_without_dropping_bytes(self):
        stop = threading.Event()
        payloads = [make_packet(2), make_packet(6)]
        udp = FakeCaptureSocket([(payload, self.sender) for payload in payloads])
        def observe(status):
            if status.state == "recording":
                stop.set()
        with patch("f1_telemetry.capture.bind_udp_socket", return_value=udp):
            result = record_capture(self.path, stop_event=stop, on_status=observe,
                                    max_preflight_bytes=sum(map(len, payloads)), max_preflight_datagrams=2)
        self.assertEqual(result.status, "saved")
        self.assertEqual([record.payload for record in iter_capture(self.path)], payloads)

    def test_invalid_settings_and_symlink_never_bind(self):
        for values in ({"connection_timeout": float("inf")}, {"sync_interval": float("nan")}, {"max_preflight_datagrams": 0}):
            with self.subTest(values=values), patch("f1_telemetry.capture.bind_udp_socket") as bind:
                with self.assertRaises(ValueError):
                    record_capture(self.path, **values)
                bind.assert_not_called()
        self.path.symlink_to(Path(self.temp.name) / "missing")
        with self.assertRaises(FileExistsError):
            record_capture(self.path)

    def run_receiver(self, *, timeout, stop, observe):
        bound = []
        ready = threading.Event()
        results, errors = [], []
        def bind(host, port):
            udp = bind_udp_socket(host, port)
            bound.append(udp.getsockname())
            ready.set()
            return udp
        def receive():
            try:
                results.append(record_capture(self.path, host="127.0.0.1", port=0,
                                              connection_timeout=timeout, stop_event=stop, on_status=observe))
            except BaseException as error:
                errors.append(error)
        with patch("f1_telemetry.capture.bind_udp_socket", side_effect=bind):
            thread = threading.Thread(target=receive)
            thread.start()
            self.assertTrue(ready.wait(2))
            try:
                yield bound[0], results, errors
            finally:
                stop.set()
                thread.join(2)
                self.assertFalse(thread.is_alive(), "receiver ignored stop during silence")
                if errors:
                    raise errors[0]

    def test_real_udp_preserves_preflight_and_active_payloads_once_then_silent_stop(self):
        from contextlib import contextmanager
        stop = threading.Event()
        connected = threading.Event()
        received = threading.Event()
        payloads = [b"unknown", make_packet(2), make_packet(6), b"", b"after-connection"]
        def observe(status):
            if status.state == "recording":
                connected.set()
                if status.records_written == len(payloads):
                    received.set()
        with contextmanager(self.run_receiver)(timeout=15, stop=stop, observe=observe) as (address, results, _errors):
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                for payload in payloads[:3]:
                    sender.sendto(payload, address)
                self.assertTrue(connected.wait(2))
                for payload in payloads[3:]:
                    sender.sendto(payload, address)
                self.assertTrue(received.wait(2))
            started = time.monotonic()
            stop.set()
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(results[0].status, "saved")
        self.assertEqual([record.payload for record in iter_capture(self.path)], payloads)

    def test_real_udp_silent_preflight_cancellation_and_timeout_create_nothing(self):
        from contextlib import contextmanager
        for mode in ("cancel", "timeout"):
            with self.subTest(mode=mode):
                stop = threading.Event()
                observed = threading.Event()
                with contextmanager(self.run_receiver)(timeout=0.05 if mode == "timeout" else 15,
                                                       stop=stop, observe=lambda status: observed.set()) as (_addr, results, _errors):
                    self.assertTrue(observed.wait(2))
                    if mode == "timeout":
                        deadline = time.monotonic() + 2
                        while not results and time.monotonic() < deadline:
                            time.sleep(0.01)
                        self.assertTrue(results)
                    else:
                        stop.set()
                self.assertEqual(results[0].status, "cancelled" if mode == "cancel" else "timed_out")
                self.assertFalse(self.path.exists())


class QuietProbeTests(unittest.TestCase):
    def test_quiet_probe_bounds_diagnostics_and_still_recognizes_valid_f1(self):
        stats = ProbeStats()
        for value in range(2000):
            payload = struct.pack("<HBBBBB", value, 24, 1, 0, 1, value % 256)
            stats.observe(payload, ("192.0.2.1", 1))
        self.assertLessEqual(len(stats.format_counts), MAX_DIAGNOSTIC_IDENTITIES)
        self.assertLessEqual(len(stats.contract_packet_counts), MAX_DIAGNOSTIC_IDENTITIES)
        self.assertGreater(stats.diagnostic_updates_omitted, 0)
        stats.observe(make_packet(2), ("192.0.2.1", 1))
        stats.observe(make_packet(6), ("192.0.2.1", 1))
        self.assertTrue(connection_ready(stats))
        self.assertLessEqual(len(stats.contract_packet_counts), MAX_DIAGNOSTIC_IDENTITIES + 256)

    def test_progress_observer_is_isolated_and_failure_does_not_stop_deadline(self):
        clock = FakeClock()
        udp = FakeSocket([], clock)
        def observe(stats, remaining):
            stats.total_bytes = 999
            raise RuntimeError("display")
        output = io.StringIO()
        with redirect_stdout(output):
            result = check_connection(udp, timeout=5, report_interval=2,
                                      monotonic=clock, on_progress=observe)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(result.status, "timed_out")
        self.assertEqual(result.stats.total_bytes, 0)
        self.assertEqual(result.observer_error_count, 2)
        self.assertIsNone(udp.timeout)
