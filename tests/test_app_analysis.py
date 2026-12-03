"""Browser-started analysis: child worker, lease, cancel/publication and recovery."""

import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from f1.packets import PacketLapData, PacketSessionHistoryData

from f1_telemetry import app_analysis
from f1_telemetry.analysis_output import write_analysis_bundle
from f1_telemetry.app_runtime import FINISHING, RECOVERING, FileLease, RecordingRuntime, TERMINAL
from f1_telemetry.capture_format import CaptureWriter
from f1_telemetry.lap_analysis import analyze_capture
from tests.test_app_inventory import rows, write_capture
from tests.test_app_runtime import free_port, wait_for
from tests.test_capture_inventory import session_packet as inventory_session_packet
from tests.test_decode_normalize import make_telemetry_packet
from tests.test_session_context import packet, session_packet


def write_time_trial(path, laps=2, session_type=18, created=42):
    """A real F1CAP Time Trial with ``laps`` complete laps the engine can analyse."""
    session = session_packet(1)
    session.session_type = session_type
    history = packet(PacketSessionHistoryData, 11, 100)
    history.num_laps = laps
    for index, lap in enumerate(history.lap_history_data[:laps]):
        lap.lap_time_in_ms = 3000 + index * 100
        lap.sector1_time_ms_part = 1000
        lap.sector2_time_ms_part = 1000
        lap.sector3_time_ms_part = 1000 + index * 100
        lap.lap_valid_bit_flags = 15
    sender = ("192.0.2.10", 20777)
    frames = ((5, 1, 0, 1), (6, 1, 99, 2990), (15, 2, 0, 1), (16, 2, 99, 3090))[:2 * laps]
    with CaptureWriter(path, created_unix_ns=created) as writer:
        writer.write_datagram(session.pack(), sender, captured_unix_ns=1)
        for frame, number, distance, elapsed in frames:
            value = packet(PacketLapData, 2, frame)
            lap = value.lap_data[0]
            lap.current_lap_num = number
            lap.lap_distance = distance
            lap.current_lap_time_in_ms = elapsed
            lap.driver_status = 1
            writer.write_datagram(value.pack(), sender, captured_unix_ns=frame)
            writer.write_datagram(make_telemetry_packet(frame_identifier=frame, overall_frame_identifier=frame),
                                  sender, captured_unix_ns=frame)
        writer.write_datagram(history.pack(), sender, captured_unix_ns=100)
    return path


def files(root):
    return {path.name: path.read_bytes() for path in sorted(Path(root).iterdir())}


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A reaped-later zombie is not running analysis code.
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class AnalysisApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.port = free_port()
        self.hold = self.root / "hold"
        holding = patch.dict(os.environ, {app_analysis.TEST_HOLD_ENV: str(self.hold)})
        holding.start()
        self.addCleanup(holding.stop)
        self.open()

    def open(self):
        from f1_telemetry.local_app import create_app
        self.runtime = RecordingRuntime(self.root / "data", udp_port=self.port)
        self.addCleanup(self.runtime.close)
        self.client = create_app(self.runtime).test_client()
        self.token = re.search(r'name="csrf-token" content="([^"]+)"', self.client.get("/sessions").text)[1]
        self.headers = {"Origin": "http://localhost", "X-CSRF-Token": self.token}

    def restart(self):
        self.runtime.close()
        self.open()

    def listing(self):
        result = self.client.get("/api/app/v1/captures")
        self.assertEqual(result.status_code, 200, result.text)
        return result.json["data"]

    def items(self):
        return {item["basename"]: item for item in self.listing()["captures"]}

    def post(self, path, payload):
        return self.client.post(path, headers=self.headers, json=payload)

    def job(self, job_id):
        return self.client.get(f"/api/app/v1/jobs/{job_id}").json["data"]["job"]

    def finished(self, job_id, timeout=20):
        return wait_for(lambda: (job := self.job(job_id)) and job["state"] in TERMINAL and job, timeout=timeout)

    def verified(self, name):
        capture_id = self.items()[name]["id"]
        result = self.post(f"/api/app/v1/captures/{capture_id}/verify", {"request_id": uuid.uuid4().hex})
        self.assertEqual(result.status_code, 202, result.text)
        self.assertEqual(self.finished(result.json["data"]["job"]["id"])["state"], "completed")
        return capture_id

    def analyse(self, capture_id, request_id=None):
        return self.post(f"/api/app/v1/captures/{capture_id}/analyze", {"request_id": request_id or uuid.uuid4().hex})

    def started(self, capture_id):
        result = self.analyse(capture_id)
        self.assertEqual(result.status_code, 202, result.text)
        return result.json["data"]["job"]

    def library_bundles(self):
        return rows(self.runtime.library_database, "SELECT bundle_id FROM bundles")

    def staging(self):
        root = app_analysis.staging_root(self.runtime)
        return sorted(path.name for path in root.iterdir()) if root.exists() else []

    def published(self):
        root = app_analysis.bundle_root(self.runtime)
        return sorted(path.name for path in root.iterdir()) if root.exists() else []

    def capture_state(self, capture_id):
        return rows(self.runtime.database, "SELECT analysis_state FROM captures WHERE id=?", capture_id)[0][0]

    def held_job(self, name="tt.f1cap"):
        write_time_trial(self.runtime.captures / name)
        capture_id = self.verified(name)
        self.hold.touch()
        job = self.started(capture_id)
        wait_for(lambda: self.job(job["id"])["worker_pid"])
        return capture_id, self.job(job["id"])

    # -- happy path ------------------------------------------------------------

    def test_analysis_becomes_ready_only_after_import_and_equals_direct_api(self):
        capture = write_time_trial(self.runtime.captures / "tt.f1cap")
        capture_id = self.verified("tt.f1cap")
        self.assertEqual((self.items()["tt.f1cap"]["analysis"], self.items()["tt.f1cap"]["can_analyse"]),
                         ("unanalysed", True))
        request_id = uuid.uuid4().hex
        result = self.analyse(capture_id, request_id)
        self.assertEqual(result.status_code, 202, result.text)
        job = result.json["data"]["job"]
        self.assertEqual((job["kind"], job["state"], job["capture_id"]), ("analyze", "analysing", capture_id))
        self.assertNotIn("percent", json.dumps(job))
        final = self.finished(job["id"])
        self.assertEqual((final["state"], final["message"]), ("ready", "Analysis ready."))
        self.assertEqual(self.library_bundles(), [(final["bundle_id"],)])
        self.assertEqual(self.capture_state(capture_id), "ready")
        item = self.items()["tt.f1cap"]
        self.assertEqual((item["analysis"], item["can_analyse"]), ("ready", False))
        self.assertEqual(item["results"][0]["bundle_id"], final["bundle_id"])
        self.assertEqual(self.client.get(f"/sessions/{final['bundle_id']}").status_code, 200)
        self.assertEqual(self.staging(), [])
        # A duplicate client request returns the same operation; a fresh one is refused.
        self.assertEqual(self.analyse(capture_id, request_id).json["data"]["job"]["id"], job["id"])
        again = self.analyse(capture_id)
        self.assertEqual(again.status_code, 409)
        self.assertIn("already has an analysis", again.json["error"]["message"])
        # Byte equality with the direct Python API for the same capture.
        direct = self.root / "direct"
        write_analysis_bundle(analyze_capture(capture, motion="auto", session_policy="time-trial"), direct)
        app_bundle = app_analysis.bundle_root(self.runtime) / final["bundle_id"]
        self.assertEqual(files(app_bundle), files(direct))
        self.assertEqual(json.loads((direct / "analysis.json").read_text())["session_policy"]["name"], "time-trial")

    def test_status_reports_truthful_stage_and_elapsed_while_running(self):
        capture_id, job = self.held_job()
        self.assertEqual((job["state"], job["stage"]), ("analysing", "Analysing laps"))
        time.sleep(0.3)
        later = self.job(job["id"])
        self.assertGreater(later["elapsed_seconds"], 0)
        self.assertNotIn("progress", later)
        listing = self.listing()
        self.assertEqual(listing["job"]["id"], job["id"])
        self.assertEqual(listing["captures"][0]["analysis"], "analysing")
        self.assertFalse(listing["captures"][0]["can_verify"])
        self.hold.unlink()
        self.assertEqual(self.finished(job["id"])["state"], "ready")

    # -- eligibility -----------------------------------------------------------

    def test_ineligible_recordings_explain_why_and_never_start(self):
        captures = self.runtime.captures
        write_time_trial(captures / "practice.f1cap", session_type=1)
        write_capture(captures / "two.f1cap", [inventory_session_packet(uid=1), inventory_session_packet(uid=2)])
        write_capture(captures / "plain.f1cap", [])
        write_time_trial(captures / "unverified.f1cap", created=43)
        for name in ("practice.f1cap", "two.f1cap", "plain.f1cap"):
            self.verified(name)
        items = self.items()
        expected = {
            "practice.f1cap": ("unsupported", "Only Time Trial can be analysed", "Only Time Trial recordings"),
            "two.f1cap": (None, None, "more than one session"),
            "plain.f1cap": ("unsupported", "No session information", "No session information"),
            "unverified.f1cap": (None, None, "Verify this recording"),
        }
        for name, (analysis, note, reason) in expected.items():
            item = items[name]
            self.assertEqual((item["analysis"], item["analysis_note"], item["can_analyse"]), (analysis, note, False), name)
            result = self.analyse(item["id"])
            self.assertEqual(result.status_code, 409, name)
            self.assertIn(reason, result.json["error"]["message"])
        self.assertEqual(items["two.f1cap"]["problem"], "More than one session recorded")
        self.assertEqual(self.analyse("nothex").status_code, 400)
        self.assertEqual(self.analyse(uuid.uuid4().hex).status_code, 404)
        self.assertEqual(rows(self.runtime.database, "SELECT COUNT(*) FROM jobs WHERE kind='analyze'"), [(0,)])

    def test_analyze_requires_browser_authority_and_exact_body(self):
        write_time_trial(self.runtime.captures / "tt.f1cap")
        capture_id = self.verified("tt.f1cap")
        path = f"/api/app/v1/captures/{capture_id}/analyze"
        payload = {"request_id": uuid.uuid4().hex}
        self.assertEqual(self.client.post(path, json=payload).status_code, 403)
        self.assertEqual(self.client.post(path, json=payload, headers={**self.headers, "Origin": "http://evil.test"}).status_code, 403)
        self.assertEqual(self.client.post(path, json=payload, headers={**self.headers, "X-CSRF-Token": "wrong"}).status_code, 403)
        self.assertEqual(self.post(path, {**payload, "capture": "/etc/passwd"}).status_code, 400)
        self.assertEqual(self.post(path, {"request_id": "../x"}).status_code, 400)
        self.assertEqual(self.client.post("/api/v1/sessions", json=payload, headers=self.headers).status_code, 405)
        self.assertEqual(rows(self.runtime.database, "SELECT COUNT(*) FROM jobs WHERE kind='analyze'"), [(0,)])

    def test_changed_file_after_verification_must_be_verified_again(self):
        path = write_time_trial(self.runtime.captures / "tt.f1cap")
        capture_id = self.verified("tt.f1cap")
        os.utime(path, ns=(1, 1))
        self.assertFalse(self.items()["tt.f1cap"]["can_analyse"])
        result = self.analyse(capture_id)
        self.assertEqual(result.status_code, 409)
        self.assertIn("Verify", result.json["error"]["message"])

    def test_single_lap_reports_no_comparable_laps(self):
        write_time_trial(self.runtime.captures / "one.f1cap", laps=1)
        capture_id = self.verified("one.f1cap")
        final = self.finished(self.started(capture_id)["id"])
        self.assertEqual(final["state"], "no_laps")
        self.assertIn("No comparable laps", final["message"])
        self.assertEqual(self.capture_state(capture_id), "no_laps")
        item = self.items()["one.f1cap"]
        self.assertEqual((item["analysis"], item["can_analyse"]), ("no_laps", False))
        self.assertEqual((self.published(), self.library_bundles(), self.staging()), ([], [], []))

    def test_recording_without_lap_telemetry_reports_a_lasting_human_reason(self):
        write_capture(self.runtime.captures / "empty.f1cap", [inventory_session_packet(mode=18)])
        capture_id = self.verified("empty.f1cap")
        final = self.finished(self.started(capture_id)["id"])
        self.assertEqual((final["state"], final["message"]),
                         ("no_laps", app_analysis.REJECTIONS["no_lap_telemetry"].message))
        item = self.items()["empty.f1cap"]
        self.assertEqual((item["analysis"], item["analysis_note"], item["can_analyse"]),
                         ("no_laps", "No lap telemetry recorded", False))

    # -- one job, cancel and publication --------------------------------------

    def test_one_expensive_job_and_cancel_reaps_child_without_output(self):
        capture_id, job = self.held_job()
        write_time_trial(self.runtime.captures / "other.f1cap", created=43)
        other = self.items()["other.f1cap"]["id"]
        self.assertEqual(self.post(f"/api/app/v1/captures/{other}/verify", {"request_id": uuid.uuid4().hex}).status_code, 409)
        self.assertEqual(self.post("/api/app/v1/probe", {"request_id": uuid.uuid4().hex}).status_code, 409)
        self.assertEqual(self.analyse(capture_id).status_code, 409)
        pid = job["worker_pid"]
        self.assertTrue(alive(pid))
        stopped = self.post(f"/api/app/v1/jobs/{job['id']}/stop", {})
        self.assertIn(stopped.status_code, (200, 202))
        final = self.finished(job["id"])
        self.assertEqual(final["state"], "cancelled")
        self.assertFalse(alive(pid))
        self.assertEqual((self.published(), self.library_bundles(), self.staging()), ([], [], []))
        self.assertIsNone(self.capture_state(capture_id))
        FileLease(self.runtime.operation_lock).close()

    def test_cancel_accepted_just_before_publication_prevents_any_output(self):
        write_time_trial(self.runtime.captures / "tt.f1cap")
        capture_id = self.verified("tt.f1cap")
        entered, release = threading.Event(), threading.Event()
        real = app_analysis._verified

        def paused(path, bundle_id=None):
            entered.set()
            release.wait(10)
            return real(path, bundle_id)

        with patch.object(app_analysis, "_verified", side_effect=paused):
            job = self.started(capture_id)
            self.assertTrue(entered.wait(10))
            self.assertEqual(self.post(f"/api/app/v1/jobs/{job['id']}/stop", {}).status_code, 202)
            release.set()
            self.assertEqual(self.finished(job["id"])["state"], "cancelled")
        self.assertEqual((self.published(), self.library_bundles(), self.staging()), ([], [], []))

    def test_cancel_during_publication_returns_finishing_and_completes(self):
        write_time_trial(self.runtime.captures / "tt.f1cap")
        capture_id = self.verified("tt.f1cap")
        entered, release = threading.Event(), threading.Event()
        real = app_analysis._import

        def paused(runtime, path):
            entered.set()
            release.wait(10)
            return real(runtime, path)

        with patch.object(app_analysis, "_import", side_effect=paused):
            job = self.started(capture_id)
            self.assertTrue(entered.wait(10))
            self.assertEqual(self.job(job["id"])["state"], "finishing")
            refused = self.post(f"/api/app/v1/jobs/{job['id']}/stop", {})
            self.assertEqual((refused.status_code, refused.json["error"]["message"]), (409, FINISHING))
            release.set()
            final = self.finished(job["id"])
        self.assertEqual(final["state"], "ready")
        self.assertEqual(self.library_bundles(), [(final["bundle_id"],)])

    def test_shutdown_during_publication_never_reports_cancelled(self):
        write_time_trial(self.runtime.captures / "tt.f1cap")
        capture_id = self.verified("tt.f1cap")
        entered, release = threading.Event(), threading.Event()
        real = app_analysis._import

        def paused(runtime, path):
            entered.set()
            release.wait(10)
            return real(runtime, path)

        with patch.object(app_analysis, "_import", side_effect=paused):
            job = self.started(capture_id)
            self.assertTrue(entered.wait(10))
            closer = threading.Thread(target=self.runtime.close)
            closer.start()
            time.sleep(0.2)
            release.set()
            closer.join(10)
        self.open()
        self.assertEqual(self.job(job["id"])["state"], "ready")
        self.assertEqual(self.capture_state(capture_id), "ready")

    # -- crash recovery ----------------------------------------------------------

    def test_failed_index_after_rename_imports_exactly_once_on_restart(self):
        write_time_trial(self.runtime.captures / "tt.f1cap")
        capture_id = self.verified("tt.f1cap")
        with patch.object(app_analysis, "_import", side_effect=sqlite3.OperationalError("disk I/O error")):
            final = self.finished(self.started(capture_id)["id"])
        self.assertEqual((final["state"], final["pending_import"]), ("error", True))
        self.assertIn("Restart the app", final["message"])
        self.assertEqual(self.published(), [final["bundle_id"]])
        self.assertEqual(self.library_bundles(), [])
        calls = []
        real = app_analysis._import
        with patch.object(app_analysis, "_import", side_effect=lambda *args: (calls.append(args), real(*args))):
            self.restart()
            recovered = self.job(final["id"])
            self.assertEqual((recovered["state"], recovered["pending_import"]), ("ready", False))
            self.restart()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.library_bundles(), [(final["bundle_id"],)])
        self.assertEqual(self.capture_state(capture_id), "ready")
        self.assertEqual(self.items()["tt.f1cap"]["analysis"], "ready")
        self.assertEqual(rows(self.runtime.database, "SELECT COUNT(*) FROM jobs WHERE kind='analyze'"), [(1,)])

    def test_crash_between_rename_and_import_is_recovered_from_the_manifest(self):
        write_time_trial(self.runtime.captures / "tt.f1cap")
        capture_id = self.verified("tt.f1cap")
        with patch.object(app_analysis, "_import", side_effect=OSError("crash stand-in")):
            final = self.finished(self.started(capture_id)["id"])
        self.runtime.close()
        # The durable state a hard kill after rename leaves behind.
        crashed = {**final, "state": "finishing", "pending_import": False}
        with closing(sqlite3.connect(self.runtime.database)) as db, db:
            db.execute("UPDATE jobs SET state=?, snapshot=? WHERE id=?", ("finishing", json.dumps(crashed), final["id"]))
        self.open()
        self.assertEqual(self.job(final["id"])["state"], "ready")
        self.assertEqual(self.library_bundles(), [(final["bundle_id"],)])

    def test_unverifiable_published_result_is_failed_not_imported(self):
        write_time_trial(self.runtime.captures / "tt.f1cap")
        capture_id = self.verified("tt.f1cap")
        with patch.object(app_analysis, "_import", side_effect=OSError("crash stand-in")):
            final = self.finished(self.started(capture_id)["id"])
        bundle = app_analysis.bundle_root(self.runtime) / final["bundle_id"]
        (bundle / "report.md").write_text("tampered")
        self.restart()
        self.assertEqual(self.job(final["id"])["state"], "failed")
        self.assertEqual(self.library_bundles(), [])
        self.assertEqual(self.items()["tt.f1cap"]["analysis"], "failed")

    def test_replacement_stays_recovering_until_old_lease_is_released(self):
        write_time_trial(self.runtime.captures / "tt.f1cap")
        capture_id = self.verified("tt.f1cap")
        self.runtime.close()
        job_id = uuid.uuid4().hex
        orphan = dict(id=job_id, kind="analyze", capture_id=capture_id, state="analysing", stage="Analysing laps",
                      basename="tt.f1cap", created=time.time(), elapsed_seconds=0, bundle_id=None)
        with closing(sqlite3.connect(self.runtime.database)) as db, db:
            db.execute("INSERT INTO jobs VALUES (?, ?, 'analyze', ?, 'analysing', ?, ?, ?)",
                       (job_id, uuid.uuid4().hex, capture_id, orphan["created"], orphan["created"], json.dumps(orphan)))
        staging = app_analysis.staging_root(self.runtime) / job_id
        staging.mkdir(parents=True)
        (staging / "partial").write_text("x")
        stranger = app_analysis.staging_root(self.runtime) / "not-a-job"
        stranger.mkdir()
        old_lease = FileLease(self.runtime.operation_lock)  # The orphaned worker's lease.
        try:
            self.open()
            self.assertTrue(self.listing()["recovering"])
            self.assertEqual(self.job(job_id)["state"], "recovering")
            refused = self.analyse(capture_id)
            self.assertEqual((refused.status_code, refused.json["error"]["message"]), (409, RECOVERING))
            self.assertEqual(self.post("/api/app/v1/probe", {"request_id": uuid.uuid4().hex}).status_code, 409)
            time.sleep(0.5)
            self.assertTrue(staging.exists())  # Never touched while the lease is held.
        finally:
            old_lease.close()
        wait_for(lambda: not self.listing()["recovering"])
        recovered = self.job(job_id)
        self.assertEqual(recovered["state"], "interrupted")
        self.assertEqual(self.capture_state(capture_id), "interrupted")
        self.assertFalse(staging.exists())
        self.assertTrue(stranger.exists())
        self.assertEqual(self.published(), [])
        item = self.items()["tt.f1cap"]
        self.assertEqual((item["analysis"], item["can_analyse"]), ("interrupted", True))
        self.assertEqual(self.finished(self.started(capture_id)["id"])["state"], "ready")

    # -- child worker contract --------------------------------------------------

    def child(self, lease_fd, parent_fd, staging, capture):
        return subprocess.Popen(
            [sys.executable, "-m", "f1_telemetry.app_analysis", "--capture", str(capture), "--staging", str(staging),
             "--lock", str(self.runtime.operation_lock), "--lease-fd", str(lease_fd), "--parent-fd", str(parent_fd)],
            pass_fds=(lease_fd, parent_fd), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)

    def test_child_refuses_to_work_without_the_lease_and_exits_on_parent_eof(self):
        capture = write_time_trial(self.runtime.captures / "tt.f1cap")
        staging = self.root / "staging"
        staging.mkdir()
        holder = FileLease(self.runtime.operation_lock)
        stranger = os.open(self.runtime.operation_lock, os.O_RDWR)
        read_end, write_end = os.pipe()
        try:
            process = self.child(stranger, read_end, staging, capture)
            self.assertEqual(process.wait(10), app_analysis.EXIT_LEASE)
            self.assertEqual(process.stdout.read(), "")
            process.stdout.close()
        finally:
            os.close(stranger)
        self.assertEqual(list(staging.iterdir()), [])
        # With the shared lease it starts, then exits on parent EOF while held.
        self.hold.touch()
        process = self.child(holder.fd, read_end, staging, capture)
        os.close(read_end)
        time.sleep(0.5)
        self.assertIsNone(process.poll())
        os.close(write_end)
        self.assertEqual(process.wait(5), app_analysis.EXIT_PARENT)
        process.stdout.close()
        self.assertEqual(list(staging.iterdir()), [])
        holder.close()


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class AnalysisProcessTests(unittest.TestCase):
    """The real app process: kill, restart and status latency during analysis."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.http_port = listener.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.http_port}"
        self.hold = self.root / "hold"
        self.env = {**os.environ, app_analysis.TEST_HOLD_ENV: str(self.hold)}
        self.command = [sys.executable, "-m", "f1_telemetry.local_app", "--data-dir", str(self.root / "data"),
                        "--port", str(self.http_port), "--udp-port", str(free_port())]
        self.processes, self.workers = [], []
        self.addCleanup(self.stop_processes)

    def stop_processes(self):
        for pid in self.workers:
            # Only our own still-running worker, never a reused process ID.
            command = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
            if "f1_telemetry.app_analysis" not in command:
                continue
            for sig in (signal.SIGCONT, signal.SIGKILL):
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    pass
        for process in self.processes:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(5)
            process.communicate()

    def request(self, method, path, value=None, timeout=2):
        data = json.dumps(value).encode() if value is not None else None
        headers = {"Origin": self.base, "X-CSRF-Token": self.token, "Content-Type": "application/json"} if data else {}
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as result:
                return result.status, json.load(result)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.load(error)

    def launch(self):
        process = subprocess.Popen(self.command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env)
        self.processes.append(process)

        def ready():
            if process.poll() is not None:
                raise AssertionError(f"App stopped during startup: {process.communicate()}")
            try:
                with urllib.request.urlopen(self.base + "/sessions", timeout=1) as result:
                    return result.read().decode()
            except (OSError, urllib.error.URLError):
                return None
        page = wait_for(ready, timeout=10)
        self.token = re.search(r'name="csrf-token" content="([^"]+)"', page)[1]
        return process

    def listing(self):
        return self.request("GET", "/api/app/v1/captures")[1]["data"]

    def job(self, job_id):
        return self.request("GET", f"/api/app/v1/jobs/{job_id}")[1]["data"]["job"]

    def finished(self, job_id, timeout=20):
        return wait_for(lambda: (job := self.job(job_id)) and job["state"] in TERMINAL and job, timeout=timeout)

    def capture_id(self, name):
        return next(item["id"] for item in self.listing()["captures"] if item["basename"] == name)

    def verify(self, capture_id, timeout=20):
        status, value = self.request("POST", f"/api/app/v1/captures/{capture_id}/verify", {"request_id": uuid.uuid4().hex})
        self.assertEqual(status, 202, value)
        self.assertEqual(self.finished(value["data"]["job"]["id"], timeout)["state"], "completed")

    def analyse(self, capture_id):
        return self.request("POST", f"/api/app/v1/captures/{capture_id}/analyze", {"request_id": uuid.uuid4().hex})

    def published(self):
        root = self.root / "data" / app_analysis.BUNDLE_DIRECTORY
        return sorted(path.name for path in root.iterdir()) if root.exists() else []

    def staging(self):
        root = self.root / "data" / "app" / app_analysis.STAGING_DIRECTORY
        return sorted(path.name for path in root.iterdir()) if root.exists() else []

    def held_analysis(self):
        self.hold.touch()
        status, value = self.analyse(self.capture)
        self.assertEqual(status, 202, value)
        job_id = value["data"]["job"]["id"]
        pid = wait_for(lambda: self.job(job_id)["worker_pid"])
        self.workers.append(pid)
        return job_id, pid

    def prepare(self):
        (self.root / "data" / "captures").mkdir(parents=True)
        write_time_trial(self.root / "data" / "captures" / "tt.f1cap")
        self.launch()
        self.capture = self.capture_id("tt.f1cap")
        self.verify(self.capture)

    def test_parent_kill_stops_worker_and_restart_never_reruns(self):
        self.prepare()
        job_id, pid = self.held_analysis()
        self.processes[-1].kill()
        self.processes[-1].wait(5)
        # The liveness pipe reaches EOF: the worker exits without the parent.
        wait_for(lambda: not alive(pid), timeout=5)
        self.launch()
        wait_for(lambda: not self.listing()["recovering"], timeout=5)
        self.assertEqual(self.job(job_id)["state"], "interrupted")
        self.assertIsNone(self.listing()["job"])
        self.assertEqual((self.published(), self.staging()), ([], []))
        self.hold.unlink()
        status, value = self.analyse(self.capture)
        self.assertEqual(status, 202, value)
        self.assertEqual(self.finished(value["data"]["job"]["id"])["state"], "ready")

    def test_replacement_recovers_only_after_the_orphaned_worker_exits(self):
        self.prepare()
        job_id, pid = self.held_analysis()
        os.kill(pid, signal.SIGSTOP)  # Keep the orphan (and its lease) alive past the parent.
        self.processes[-1].kill()
        self.processes[-1].wait(5)
        self.launch()
        self.assertTrue(self.listing()["recovering"])
        self.assertEqual(self.job(job_id)["state"], "recovering")
        status, value = self.analyse(self.capture)
        self.assertEqual((status, value["error"]["message"]), (409, RECOVERING))
        self.assertEqual(self.staging(), [job_id])
        self.assertTrue(alive(pid))  # Never killed by the replacement.
        os.kill(pid, signal.SIGCONT)
        wait_for(lambda: not alive(pid), timeout=5)
        wait_for(lambda: not self.listing()["recovering"], timeout=5)
        self.assertEqual(self.job(job_id)["state"], "interrupted")
        self.assertEqual((self.published(), self.staging()), ([], []))

    def test_status_latency_during_analysis(self):
        """p95 parent status latency over 20 polls while an analysis runs (engine time excluded)."""
        monaco = os.environ.get("F1_TELEMETRY_MONACO_CAPTURE")
        captures = self.root / "data" / "captures"
        captures.mkdir(parents=True)
        if monaco:
            # An APFS clone (or copy) of the locked capture; the original is never written.
            subprocess.run(["cp", "-c", monaco, str(captures / "monaco.f1cap")], check=True)
            name, source = "monaco.f1cap", f"Monaco ({Path(monaco).stat().st_size} bytes)"
        else:
            write_time_trial(captures / "tt.f1cap")
            name, source = "tt.f1cap", "synthetic two-lap Time Trial, worker held in its analysing stage"
        self.launch()
        capture_id = self.capture_id(name)
        self.verify(capture_id, timeout=600)
        if not monaco:
            self.hold.touch()
        status, value = self.analyse(capture_id)
        self.assertEqual(status, 202, value)
        job_id = value["data"]["job"]["id"]
        self.workers.append(wait_for(lambda: self.job(job_id)["worker_pid"]))
        samples = []
        for _ in range(20):
            started = time.perf_counter()
            job = self.job(job_id)
            samples.append(time.perf_counter() - started)
            self.assertIn(job["state"], ("analysing", "finishing"), "analysis finished before 20 samples")
            time.sleep(0.25)
        samples.sort()
        p95 = samples[18]
        print(f"\nStatus latency during analysis ({source}): p50 {samples[9] * 1000:.1f} ms, "
              f"p95 {p95 * 1000:.1f} ms, max {samples[-1] * 1000:.1f} ms; stage {job['stage']!r}", file=sys.stderr)
        self.assertLess(p95, 0.3)
        self.request("POST", f"/api/app/v1/jobs/{job_id}/stop", {})
        self.assertEqual(self.finished(job_id, timeout=30)["state"], "cancelled")


if __name__ == "__main__":
    unittest.main()
