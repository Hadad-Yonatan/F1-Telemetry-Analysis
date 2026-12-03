"""Record start refusals: background work, unwritable captures and truthful write failures."""

import os
import socket
import stat
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from f1_telemetry.app_runtime import AppError, FileLease, RecordingRuntime
from tests.test_app_runtime import free_port, wait_for
from tests.test_capture import make_packet


class RecordStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.port = free_port()
        self.runtime = RecordingRuntime(self.root, udp_port=self.port, connection_timeout=2)
        self.addCleanup(self.runtime.close)

    def read_only_captures(self):
        if os.geteuid() == 0:  # chmod cannot deny the superuser.
            self.skipTest("Permission checks do not apply to the superuser.")
        mode = stat.S_IMODE(self.runtime.captures.stat().st_mode)
        os.chmod(self.runtime.captures, 0o555)
        # Restored before the temporary directory (and the runtime) are cleaned up.
        self.addCleanup(os.chmod, self.runtime.captures, mode)

    def finished(self, job_id):
        return wait_for(lambda: (job := self.runtime.status(job_id)) and job["state"] not in
                        ("waiting", "connected", "recording", "stopping") and job)

    def test_unwritable_captures_refuse_recording_before_listening(self):
        self.read_only_captures()
        with self.assertRaises(AppError) as raised:
            self.runtime.start("record", uuid.uuid4().hex)
        self.assertEqual(raised.exception.status, 503)
        self.assertIn("Recordings folder (captures/) can’t be written", str(raised.exception))
        self.assertIn("Nothing was recorded", str(raised.exception))
        # No job, no registry row, no file and no held lease or receiver.
        self.assertIsNone(self.runtime.status())
        self.assertIsNone(self.runtime._active)
        self.assertEqual(list(self.runtime.captures.iterdir()), [])
        FileLease(self.runtime.operation_lock).close()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.bind(("127.0.0.1", self.port))
        # A connection check saves nothing, so it does not need a writable folder.
        probe = self.runtime.start("probe", uuid.uuid4().hex)
        self.runtime.stop(probe["id"])
        self.assertEqual(self.finished(probe["id"])["state"], "cancelled")

    def test_writable_preflight_leaves_no_file_behind(self):
        self.runtime.connection_timeout = 0.1
        job = self.runtime.start("record", uuid.uuid4().hex)
        self.assertEqual(self.finished(job["id"])["state"], "timed_out")
        self.assertEqual(list(self.runtime.captures.iterdir()), [])

    def test_file_creation_failure_says_nothing_was_saved(self):
        job = self.runtime.start("record", uuid.uuid4().hex)
        wait_for(lambda: self.runtime.status()["listening"])
        # The folder becomes unwritable after the start check, before telemetry arrives.
        self.read_only_captures()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            for payload in (make_packet(2), make_packet(6)):
                udp.sendto(payload, ("127.0.0.1", self.port))
        result = self.finished(job["id"])
        self.assertEqual(result["state"], "error")
        self.assertIn("Nothing was saved", result["message"])
        self.assertNotIn("kept", result["message"])
        self.assertEqual(list(self.runtime.captures.iterdir()), [])

    def test_background_work_refuses_recording_and_names_where_to_cancel(self):
        expected = {"verify": ("being verified", "cancel it in Sessions."),
                    "analyze": ("being analysed", "Sessions or on its lap selection page"),
                    "rebuild_index": ("session index is being rebuilt", "Sessions or Settings")}
        for kind, phrases in expected.items():
            with self.subTest(kind=kind):
                started = threading.Event()

                def work(job, stop, update):
                    started.set()
                    stop.wait(5)
                    return "cancelled", "Cancelled.", None

                job = self.runtime.start_background(kind, uuid.uuid4().hex, None, {"state": "working"}, work)
                started.wait(2)
                for operation in ("record", "probe"):
                    with self.assertRaises(AppError) as raised:
                        self.runtime.start(operation, uuid.uuid4().hex)
                    self.assertEqual(raised.exception.status, 409)
                    for phrase in phrases:
                        self.assertIn(phrase, str(raised.exception))
                self.runtime.stop(job["id"])
                wait_for(lambda: self.runtime.background_status() is None)
        self.assertIsNone(self.runtime.status())

    def test_status_endpoint_reports_running_background_operation(self):
        from f1_telemetry.local_app import create_app

        client = create_app(self.runtime).test_client()
        data = client.get("/api/app/v1/status").get_json()["data"]
        self.assertEqual(data, {"job": None, "operation": None, "recovering": False})
        started = threading.Event()

        def work(job, stop, update):
            started.set()
            stop.wait(5)
            return "cancelled", "Cancelled.", None

        job = self.runtime.start_background("verify", uuid.uuid4().hex, None, {"state": "verifying"}, work)
        started.wait(2)
        data = client.get("/api/app/v1/status").get_json()["data"]
        self.assertIsNone(data["job"])  # The recording job stays separate from background work.
        self.assertEqual((data["operation"]["id"], data["operation"]["kind"], data["operation"]["state"]),
                         (job["id"], "verify", "verifying"))
        self.assertIsInstance(data["operation"]["elapsed_seconds"], float)
        self.runtime.stop(job["id"])
        wait_for(lambda: self.runtime.background_status() is None)
        self.assertIsNone(client.get("/api/app/v1/status").get_json()["data"]["operation"])


if __name__ == "__main__":
    unittest.main()
