"""Observable recording ownership, persistence and real UDP behavior."""

from contextlib import closing
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from f1_telemetry import app_runtime
from f1_telemetry.app_runtime import AppError, FileLease, RecordingRuntime, TERMINAL
from f1_telemetry.capture_format import iter_capture
from f1_telemetry.capture_format import CaptureWriter
from tests.test_capture import make_packet


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.bind(("127.0.0.1", 0))
        return udp.getsockname()[1]


def wait_for(predicate, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("Operation did not reach the expected state")


def bound(port):
    """Report whether ``port`` is taken by binding it ourselves.

    This briefly owns the port, so never poll it while a runtime may be about to
    bind: wait for the runtime's ``listening`` signal first.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        try:
            udp.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


class RecordingRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.port = free_port()
        self.runtime = RecordingRuntime(self.root, udp_port=self.port)
        self.addCleanup(self.runtime.close)

    def start_recording(self):
        job = self.runtime.start("record", uuid.uuid4().hex)
        wait_for(lambda: self.runtime.status()["listening"])
        self.assertTrue(bound(self.port))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            for payload in (make_packet(2), make_packet(6), b""):
                udp.sendto(payload, ("127.0.0.1", self.port))
        wait_for(lambda: self.runtime.status()["records_written"] == 3)
        return job

    def finished(self):
        return wait_for(lambda: (job := self.runtime.status()) and job["state"] in TERMINAL and job)

    def test_real_udp_preserves_all_bytes_and_silent_stop_saves_after_close(self):
        job = self.start_recording()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.sendto(b"later", ("127.0.0.1", self.port))
        wait_for(lambda: self.runtime.status()["records_written"] == 4)
        started = time.monotonic()
        self.assertEqual(self.runtime.stop(job["id"])["state"], "stopping")
        result = self.finished()
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(result["state"], "saved")
        capture = self.root / "captures" / result["filename"]
        self.assertEqual([r.payload for r in iter_capture(capture)], [make_packet(2), make_packet(6), b"", b"later"])
        self.assertEqual(self.runtime.stop(job["id"])["state"], "saved")
        self.runtime.close()
        reopened = RecordingRuntime(self.root, udp_port=self.port)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.status(job["id"])["state"], "saved")

    def test_probe_creates_no_capture_and_reports_last_check_not_live_status(self):
        self.runtime.start("probe", uuid.uuid4().hex)
        wait_for(lambda: self.runtime.status()["listening"])
        self.assertTrue(bound(self.port))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            for payload in (make_packet(2), make_packet(6)):
                udp.sendto(payload, ("127.0.0.1", self.port))
        result = self.finished()
        self.assertEqual(result["state"], "completed")
        self.assertIn("last check", result["message"])
        self.assertEqual(list(self.runtime.captures.iterdir()), [])

    def test_listening_is_reported_only_while_the_udp_socket_is_bound(self):
        for kind in ("probe", "record"):
            with self.subTest(kind=kind):
                seen = []
                def observed(host, port, real=app_runtime.bind_udp_socket):
                    seen.append(self.runtime.status()["listening"])
                    return real(host, port)
                with patch("f1_telemetry.app_runtime.bind_udp_socket", observed), \
                        patch("f1_telemetry.capture.bind_udp_socket", observed):
                    job = self.runtime.start(kind, uuid.uuid4().hex)
                    wait_for(lambda: self.runtime.status()["listening"])
                self.assertEqual(seen, [False])
                self.assertTrue(bound(self.port))
                self.runtime.stop(job["id"])
                self.assertFalse(self.finished()["listening"])
                self.assertFalse(bound(self.port))

    def test_request_retries_and_conflicts_create_one_job(self):
        request_id = uuid.uuid4().hex
        first = self.runtime.start("record", request_id)
        second = self.runtime.start("record", request_id)
        self.assertEqual(first["id"], second["id"])
        for kind, key in (("probe", request_id), ("probe", uuid.uuid4().hex)):
            with self.assertRaises(AppError) as error:
                self.runtime.start(kind, key)
            self.assertEqual(error.exception.status, 409)
        self.runtime.stop(first["id"])
        self.assertEqual(self.finished()["state"], "cancelled")
        with closing(sqlite3.connect(self.runtime.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)

    def test_stale_signal_recovers_on_empty_datagram_without_ending_capture(self):
        job = self.start_recording()
        wait_for(lambda: self.runtime.status()["receiving_stale"], timeout=4)
        self.assertEqual(self.runtime.status()["state"], "recording")
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.sendto(b"", ("127.0.0.1", self.port))
        wait_for(lambda: self.runtime.status()["records_written"] == 4)
        self.assertFalse(self.runtime.status()["receiving_stale"])
        self.runtime.stop(job["id"])
        self.finished()

    def test_singleton_and_operation_lease_prevent_competing_owners(self):
        with self.assertRaises(AppError):
            RecordingRuntime(self.root, udp_port=self.port)
        lease = FileLease(self.runtime.operation_lock)
        try:
            with self.assertRaises(AppError):
                self.runtime.start("probe", uuid.uuid4().hex)
        finally:
            lease.close()
        self.assertIsNone(self.runtime.status())
        self.runtime.close()
        replacement = RecordingRuntime(self.root, udp_port=self.port)
        replacement.close()

    def test_graceful_close_waits_for_receiver_and_prevents_new_start(self):
        job = self.start_recording()
        self.runtime.close()
        self.assertEqual(self.runtime.status(job["id"])["state"], "saved")
        self.assertFalse(bound(self.port))
        with self.assertRaises(AppError):
            self.runtime.start("record", uuid.uuid4().hex)

    def test_close_holds_singleton_until_recording_flush_finishes(self):
        self.start_recording()
        entered, release = threading.Event(), threading.Event()
        original = CaptureWriter.close
        def slow_close(writer):
            entered.set()
            release.wait(4)
            original(writer)
        with patch.object(CaptureWriter, "close", slow_close):
            closer = threading.Thread(target=self.runtime.close)
            closer.start()
            try:
                self.assertTrue(entered.wait(2))
                with self.assertRaises(AppError):
                    RecordingRuntime(self.root, udp_port=self.port)
                with self.assertRaises(AppError):
                    self.runtime.start("probe", uuid.uuid4().hex)
            finally:
                release.set()
                closer.join(4)
            self.assertFalse(closer.is_alive())
        self.assertEqual(self.runtime.status()["state"], "saved")

    def test_storage_failure_keeps_raw_data_and_does_not_claim_saved(self):
        job = self.start_recording()
        with patch.object(CaptureWriter, "sync", side_effect=OSError("disk full")):
            self.runtime.stop(job["id"])
            result = self.finished()
        self.assertEqual(result["state"], "error")
        self.assertTrue((self.runtime.captures / job["filename"]).is_file())

    def test_final_registry_failure_never_claims_saved_and_restart_marks_interrupted(self):
        job = self.start_recording()
        with patch.object(self.runtime, "_write", side_effect=sqlite3.OperationalError("disk full")):
            self.runtime.stop(job["id"])
            result = self.finished()
        self.assertEqual(result["state"], "error")
        self.assertEqual(len(list(iter_capture(self.runtime.captures / result["filename"]))), 3)
        self.runtime.close()
        replacement = RecordingRuntime(self.root, udp_port=self.port)
        self.addCleanup(replacement.close)
        self.assertEqual(replacement.status(job["id"])["state"], "interrupted")

    def test_start_failure_and_registry_failure_release_lease_and_slot(self):
        with patch("f1_telemetry.app_runtime.threading.Thread.start", side_effect=RuntimeError("no threads")), patch.object(self.runtime, "_write", side_effect=sqlite3.OperationalError("no disk")):
            with self.assertRaises(AppError):
                self.runtime.start("record", uuid.uuid4().hex)
        lease = FileLease(self.runtime.operation_lock)
        lease.close()
        job = self.runtime.start("probe", uuid.uuid4().hex)
        self.runtime.stop(job["id"])
        self.finished()

    def test_bind_error_and_preflight_timeout_never_create_capture(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as owner:
            owner.bind(("127.0.0.1", self.port))
            self.runtime.start("record", uuid.uuid4().hex)
            result = self.finished()
            self.assertEqual(result["state"], "error")
            self.assertFalse(result["listening"])
        self.runtime.connection_timeout = 0.1
        self.runtime.start("record", uuid.uuid4().hex)
        self.assertEqual(self.finished()["state"], "timed_out")
        self.assertEqual(list(self.runtime.captures.iterdir()), [])

    def test_symlinks_replaced_directories_and_invalid_ids_are_rejected(self):
        for bad in ("../target", "", "z" * 32):
            with self.assertRaises(AppError):
                self.runtime.status(bad)
        self.runtime.close()
        self.runtime.database.unlink()
        outside = self.root / "outside.sqlite3"
        outside.write_bytes(b"original")
        self.runtime.database.symlink_to(outside)
        with self.assertRaises(AppError):
            RecordingRuntime(self.root)
        self.assertEqual(outside.read_bytes(), b"original")
