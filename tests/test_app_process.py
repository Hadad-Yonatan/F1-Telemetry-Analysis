"""Exercise the actual CLI process, locks and shutdown signals."""

import json
from contextlib import closing
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import uuid
from importlib.util import find_spec
from pathlib import Path

from f1_telemetry.capture_format import iter_capture
from tests.test_app_runtime import bound, free_port, wait_for
from tests.test_capture import make_packet


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class AppProcessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.http_port = listener.getsockname()[1]
        self.udp_port = free_port()
        self.base = f"http://127.0.0.1:{self.http_port}"
        self.command = [sys.executable, "-m", "f1_telemetry.local_app", "--data-dir", str(self.root),
                        "--port", str(self.http_port), "--udp-port", str(self.udp_port)]
        self.processes = []
        self.addCleanup(self.stop_processes)

    def stop_processes(self):
        for process in self.processes:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(5)
            process.communicate()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=1) as result:
            return result.read().decode()

    def launch(self):
        process = subprocess.Popen(self.command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.processes.append(process)
        def ready():
            if process.poll() is not None:
                raise AssertionError(f"App stopped during startup: {process.communicate()}")
            try:
                return self.get("/")
            except (OSError, urllib.error.URLError):
                return None
        page = wait_for(ready, timeout=8)
        self.token = re.search(r'name="csrf-token" content="([^"]+)"', page)[1]
        return process

    def post(self, path, value):
        request = urllib.request.Request(self.base + path, data=json.dumps(value).encode(),
                    headers={"Origin": self.base, "X-CSRF-Token": self.token, "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=2) as result:
            return json.load(result)["data"]["job"]

    def status(self):
        return json.loads(self.get("/api/app/v1/status"))["data"]["job"]

    def record(self):
        job = self.post("/api/app/v1/record", {"request_id": uuid.uuid4().hex})
        wait_for(lambda: self.status()["listening"])
        self.assertTrue(bound(self.udp_port))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            for packet in (make_packet(2), make_packet(6), b""):
                udp.sendto(packet, ("127.0.0.1", self.udp_port))
        wait_for(lambda: self.status()["records_written"] == 3)
        return job

    def test_second_process_cannot_take_ownership_and_sigterm_saves_recording(self):
        process = self.launch()
        job = self.record()
        competing = subprocess.run(self.command, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(competing.returncode, 0)
        self.assertIn("already running", competing.stderr)
        self.assertEqual(self.status()["id"], job["id"])
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(5), 0)
        with closing(sqlite3.connect(self.root / "app" / "app.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT state FROM jobs WHERE id=?", (job["id"],)).fetchone()[0], "saved")
        raw = self.root / "captures" / job["filename"]
        self.assertEqual([r.payload for r in iter_capture(raw)], [make_packet(2), make_packet(6), b""])

    def test_hard_kill_restart_preserves_interrupted_capture_without_resuming(self):
        process = self.launch()
        job = self.record()
        process.kill()
        process.wait(5)
        raw = self.root / "captures" / job["filename"]
        original = raw.read_bytes()
        self.launch()
        result = self.status()
        self.assertEqual(result["state"], "interrupted")
        self.assertEqual(result["id"], job["id"])
        self.assertEqual(raw.read_bytes(), original)
        self.assertFalse(bound(self.udp_port))
        probe = self.post("/api/app/v1/probe", {"request_id": uuid.uuid4().hex})
        self.post(f'/api/app/v1/jobs/{probe["id"]}/stop', {})

    def test_cli_rejects_non_loopback_http_host_before_creating_data(self):
        result = subprocess.run(self.command + ["--host", "0.0.0.0"], capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid choice", result.stderr)
        self.assertEqual(list(self.root.iterdir()), [])
