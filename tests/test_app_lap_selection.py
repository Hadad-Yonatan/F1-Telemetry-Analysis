"""Choosing the reference and comparison laps after the first browser analysis."""

import json
import os
import re
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from f1.packets import PacketLapData, PacketSessionHistoryData

from f1_telemetry import app_analysis
from f1_telemetry.analysis_output import write_analysis_bundle
from f1_telemetry.app_runtime import TERMINAL, RecordingRuntime
from f1_telemetry.capture_format import CaptureWriter
from f1_telemetry.lap_analysis import analyze_capture
from tests.test_app_analysis import files
from tests.test_app_inventory import rows
from tests.test_app_runtime import free_port, wait_for
from tests.test_decode_normalize import make_telemetry_packet
from tests.test_session_context import packet, session_packet


def write_laps(path, times=(3200, 3000, 3100, 3300), invalid=(4,), created=42):
    """A real F1CAP Time Trial; lap N takes ``times[N-1]`` ms and laps in ``invalid`` are flagged invalid."""
    session = session_packet(1)
    session.session_type = 18
    history = packet(PacketSessionHistoryData, 11, 1000)
    history.num_laps = len(times)
    for index, lap in enumerate(history.lap_history_data[:len(times)]):
        lap.lap_time_in_ms = times[index]
        lap.sector1_time_ms_part = 1000
        lap.sector2_time_ms_part = 1000
        lap.sector3_time_ms_part = times[index] - 2000
        lap.lap_valid_bit_flags = 0 if index + 1 in invalid else 15
    sender = ("192.0.2.10", 20777)
    with CaptureWriter(path, created_unix_ns=created) as writer:
        writer.write_datagram(session.pack(), sender, captured_unix_ns=1)
        for number, lap_time in enumerate(times, 1):
            for frame, distance, elapsed in ((10 * number + 5, 0, 1), (10 * number + 6, 99, lap_time - 10)):
                value = packet(PacketLapData, 2, frame)
                lap = value.lap_data[0]
                lap.current_lap_num = number
                lap.lap_distance = distance
                lap.current_lap_time_in_ms = elapsed
                lap.driver_status = 1
                writer.write_datagram(value.pack(), sender, captured_unix_ns=frame)
                writer.write_datagram(make_telemetry_packet(frame_identifier=frame, overall_frame_identifier=frame),
                                      sender, captured_unix_ns=frame)
        writer.write_datagram(history.pack(), sender, captured_unix_ns=1000)
    return path


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class LapSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="t6-laps-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.hold = self.root / "hold"
        holding = patch.dict(os.environ, {app_analysis.TEST_HOLD_ENV: str(self.hold)})
        holding.start()
        self.addCleanup(holding.stop)
        self.open()

    def open(self):
        from f1_telemetry.local_app import create_app
        self.runtime = RecordingRuntime(self.root / "data", udp_port=free_port())
        self.addCleanup(self.runtime.close)
        self.client = create_app(self.runtime).test_client()
        self.token = re.search(r'name="csrf-token" content="([^"]+)"', self.client.get("/analysis/" + "a" * 32).text)[1]
        self.headers = {"Origin": "http://localhost", "X-CSRF-Token": self.token}

    def post(self, path, payload):
        return self.client.post(path, headers=self.headers, json=payload)

    def job(self, job_id):
        return self.client.get(f"/api/app/v1/jobs/{job_id}").json["data"]["job"]

    def finished(self, job_id):
        return wait_for(lambda: (job := self.job(job_id)) and job["state"] in TERMINAL and job, timeout=20)

    def capture_id(self, name="tt.f1cap"):
        items = {item["basename"]: item for item in self.client.get("/api/app/v1/captures").json["data"]["captures"]}
        return items[name]["id"]

    def verified(self, name="tt.f1cap"):
        capture_id = self.capture_id(name)
        result = self.post(f"/api/app/v1/captures/{capture_id}/verify", {"request_id": uuid.uuid4().hex})
        self.assertEqual(self.finished(result.json["data"]["job"]["id"])["state"], "completed")
        return capture_id

    def analysed(self, name="tt.f1cap", **kwargs):
        path = write_laps(self.runtime.captures / name, **kwargs)
        capture_id = self.verified(name)
        result = self.post(f"/api/app/v1/captures/{capture_id}/analyze", {"request_id": uuid.uuid4().hex})
        final = self.finished(result.json["data"]["job"]["id"])
        self.assertEqual(final["state"], "ready", final)
        return path, capture_id, final

    def choose(self, capture_id, reference, comparisons, request_id=None):
        return self.post(f"/api/app/v1/captures/{capture_id}/analyze",
                         {"request_id": request_id or uuid.uuid4().hex,
                          "reference_lap": reference, "comparison_laps": comparisons})

    def laps(self, capture_id):
        return self.client.get(f"/api/app/v1/captures/{capture_id}/laps")

    def analyze_jobs(self):
        return rows(self.runtime.database, "SELECT COUNT(*) FROM jobs WHERE kind='analyze'")[0][0]

    def published(self):
        return sorted(path.name for path in app_analysis.bundle_root(self.runtime).iterdir())

    def direct(self, capture, name, **selection):
        target = self.root / name
        write_analysis_bundle(analyze_capture(capture, motion="auto", session_policy="time-trial", **selection),
                              target)
        return files(target)

    # -- lap list -----------------------------------------------------------------

    def test_lap_list_needs_a_first_analysis(self):
        write_laps(self.runtime.captures / "tt.f1cap")
        capture_id = self.capture_id()
        self.assertEqual(self.laps(capture_id).status_code, 409)
        self.verified()
        missing = self.laps(capture_id)
        self.assertEqual(missing.status_code, 409)
        self.assertIn("Analyse this recording first", missing.json["error"]["message"])
        self.assertEqual(self.laps("f" * 32).status_code, 404)
        self.assertEqual(self.laps("not-an-id").status_code, 400)

    def test_lap_list_shows_times_eligibility_reasons_and_default(self):
        _, capture_id, final = self.analysed()
        data = self.laps(capture_id).json["data"]
        self.assertEqual([(lap["lap_number"], lap["lap_time"], lap["eligible"]) for lap in data["laps"]],
                         [(1, "0:03.200", True), (2, "0:03.000", True), (3, "0:03.100", True), (4, "0:03.300", False)])
        self.assertEqual(data["laps"][3]["reason"], "officially invalid")
        self.assertIn("The game marked this lap invalid", data["laps"][3]["explanation"])
        # The default is what the first analysis ran: fastest valid lap against all other valid laps.
        self.assertEqual(data["default"], {"reference_lap": 2, "comparison_laps": [1, 3]})
        self.assertEqual(data["results"], [{"bundle_id": final["bundle_id"], "reference_lap": 2,
                                            "comparison_laps": [1, 3], "default": True}])
        self.assertEqual(data["capture"]["id"], capture_id)
        self.assertIsNone(data["job"])

    # -- re-running with a chosen selection -----------------------------------------

    def test_two_selections_equal_the_direct_api_and_repeat_returns_the_existing_result(self):
        capture, capture_id, first = self.analysed()
        outputs = {}
        for reference, comparisons in ((3, [2]), (1, [3, 2])):
            request_id = uuid.uuid4().hex
            result = self.choose(capture_id, reference, comparisons, request_id)
            self.assertEqual(result.status_code, 202, result.text)
            job = result.json["data"]["job"]
            self.assertEqual((job["reference_lap"], job["comparison_laps"]), (reference, sorted(comparisons)))
            final = self.finished(job["id"])
            self.assertEqual(final["state"], "ready", final)
            self.assertNotEqual(final["bundle_id"], first["bundle_id"])
            app_bundle = files(app_analysis.bundle_root(self.runtime) / final["bundle_id"])
            # Value/byte equality with the direct Python API for the same selection.
            self.assertEqual(app_bundle, self.direct(capture, f"direct-{reference}", reference_lap=reference,
                                                    comparison_laps=sorted(comparisons)))
            document = json.loads(app_bundle["analysis.json"])
            self.assertEqual(document["selected_reference_lap"], reference)
            self.assertEqual([item["comparison_lap"] for item in document["comparisons"]], sorted(comparisons))
            outputs[(reference, tuple(sorted(comparisons)))] = final["bundle_id"]
            # The same client request returns the same operation.
            self.assertEqual(self.choose(capture_id, reference, comparisons, request_id).json["data"]["job"]["id"],
                             job["id"])
        jobs = self.analyze_jobs()
        # A new request for an identical selection (any order) returns the existing result, no new job.
        again = self.choose(capture_id, 1, [2, 3])
        self.assertEqual(again.status_code, 200, again.text)
        self.assertIsNone(again.json["data"]["job"])
        self.assertEqual(again.json["data"]["result"]["bundle_id"], outputs[(1, (2, 3))])
        default = self.choose(capture_id, 2, [3, 1])
        self.assertEqual(default.json["data"]["result"]["bundle_id"], first["bundle_id"])
        self.assertEqual(self.analyze_jobs(), jobs)
        self.assertEqual(len(self.published()), 3)
        listed = self.laps(capture_id).json["data"]["results"]
        self.assertEqual(sorted((item["reference_lap"], tuple(item["comparison_laps"])) for item in listed),
                         [(1, (2, 3)), (2, (1, 3)), (3, (2,))])
        # Every result opens as its own immutable session.
        for item in listed:
            self.assertEqual(self.client.get(f"/sessions/{item['bundle_id']}").status_code, 200)

    def test_identical_request_while_running_returns_the_running_operation(self):
        _, capture_id, _ = self.analysed()
        self.hold.touch()
        first = self.choose(capture_id, 3, [1])
        self.assertEqual(first.status_code, 202, first.text)
        job = first.json["data"]["job"]
        second = self.choose(capture_id, 3, [1])
        self.assertEqual(second.json["data"]["job"]["id"], job["id"])
        # A different selection waits for the single expensive operation.
        busy = self.choose(capture_id, 1, [3])
        self.assertEqual(busy.status_code, 409)
        listed = self.laps(capture_id).json["data"]
        self.assertEqual(listed["job"]["id"], job["id"])
        self.hold.unlink()
        self.assertEqual(self.finished(job["id"])["state"], "ready")

    def test_rerun_failure_keeps_the_recording_analysed(self):
        _, capture_id, _ = self.analysed()
        with patch.object(app_analysis.CaptureAnalysis, "_publish",
                          return_value=("failed", "stand-in failure", None)):
            final = self.finished(self.choose(capture_id, 3, [1]).json["data"]["job"]["id"])
        self.assertEqual(final["state"], "failed")
        self.assertEqual(rows(self.runtime.database, "SELECT analysis_state FROM captures WHERE id=?", capture_id),
                         [("ready",)])

    # -- rejected selections ------------------------------------------------------

    def test_invalid_selections_are_rejected_with_clear_messages(self):
        _, capture_id, _ = self.analysed()
        other = self.analysed("other.f1cap", times=(3000, 3100, 3200, 3300, 3400, 3500), invalid=(), created=43)[1]
        jobs = self.analyze_jobs()
        cases = [
            ((2, [2, 1]), 422, "can't also be compared with itself"),
            ((2, []), 422, "at least one lap"),
            ((2, [1, 1]), 422, "only once"),
            ((4, [1]), 422, "Lap 4 can't be the reference: The game marked this lap invalid"),
            ((2, [4]), 422, "Lap 4 can't be compared"),
            ((2, [9]), 422, "Lap 9 is not part of this recording"),
            # Lap 6 exists only in the other recording.
            ((2, [6]), 422, "Lap 6 is not part of this recording"),
            ((True, [1]), 400, "reference lap"),
            (("2", [1]), 400, "reference lap"),
            ((2.0, [1]), 400, "reference lap"),
            ((2, "1"), 400, "list of lap numbers"),
            ((2, [1.5]), 400, "list of lap numbers"),
            ((2, [None]), 400, "list of lap numbers"),
            ((-1, [1]), 400, "reference lap"),
        ]
        for (reference, comparisons), status, message in cases:
            with self.subTest(reference=reference, comparisons=comparisons):
                result = self.choose(capture_id, reference, comparisons)
                self.assertEqual(result.status_code, status, result.text)
                self.assertIn(message, result.json["error"]["message"])
        started = self.choose(other, 6, [1])
        self.assertEqual(started.status_code, 202, started.text)
        self.assertEqual(self.finished(started.json["data"]["job"]["id"])["state"], "ready")
        path = f"/api/app/v1/captures/{capture_id}/analyze"
        for payload in ({"request_id": uuid.uuid4().hex, "reference_lap": 2},
                        {"request_id": uuid.uuid4().hex, "comparison_laps": [1]},
                        {"request_id": uuid.uuid4().hex, "reference_lap": 2, "comparison_laps": [1], "capture": "x"},
                        [2, [1]]):
            with self.subTest(payload=payload):
                result = self.post(path, payload)
                self.assertEqual(result.status_code, 400)
                self.assertIn("Unexpected or missing request fields", result.json["error"]["message"])
        self.assertEqual(self.post(path, None).status_code, 415)
        self.assertEqual(self.client.post(path, data="{", content_type="application/json",
                                          headers=self.headers).status_code, 400)
        # Browser authority guards apply to selections exactly as to first analyses.
        self.assertEqual(self.client.post(path, json={"request_id": uuid.uuid4().hex, "reference_lap": 3,
                                                      "comparison_laps": [1]}).status_code, 403)
        self.assertEqual(self.analyze_jobs(), jobs + 1)

    def test_selection_needs_a_first_analysis_and_an_unchanged_verified_file(self):
        write_laps(self.runtime.captures / "tt.f1cap")
        capture_id = self.verified()
        first = self.choose(capture_id, 2, [1])
        self.assertEqual(first.status_code, 409)
        self.assertIn("Analyse this recording first", first.json["error"]["message"])
        result = self.post(f"/api/app/v1/captures/{capture_id}/analyze", {"request_id": uuid.uuid4().hex})
        self.finished(result.json["data"]["job"]["id"])
        os.utime(self.runtime.captures / "tt.f1cap", ns=(1, 1))
        changed = self.choose(capture_id, 3, [1])
        self.assertEqual(changed.status_code, 409)
        self.assertIn("changed since it was verified", changed.json["error"]["message"])

    def test_lap_page_carries_the_token_and_the_index_stays_read_only(self):
        page = self.client.get("/analysis/" + "a" * 32 + "?reference=2&compare=1,3")
        self.assertEqual(page.status_code, 200)
        self.assertIn('name="csrf-token"', page.text)
        self.assertIn('data-capture="' + "a" * 32 + '"', page.text)
        self.assertIn("laps.js", page.text)
        self.assertRegex(page.text, r'aria-current="page"><svg[^>]*>.*?</svg>Analysis</a>')
        self.assertEqual(self.client.get("/analysis/not-an-id").status_code, 404)
        index = self.client.get("/analysis").text
        self.assertNotIn('name="csrf-token"', index)
        self.assertIn('id="lap-picker-list"', index)
        self.assertNotIn('id="lap-form"', index)

    def test_damaged_existing_result_is_rerun_instead_of_reused(self):
        capture, capture_id, _ = self.analysed()
        first = self.finished(self.choose(capture_id, 3, [1]).json["data"]["job"]["id"])
        bundle = app_analysis.bundle_root(self.runtime) / first["bundle_id"]
        (bundle / "report.md").write_text("tampered")
        again = self.choose(capture_id, 3, [1])
        self.assertEqual(again.status_code, 202, again.text)
        done = self.finished(again.json["data"]["job"]["id"])
        self.assertEqual((done["state"], done["bundle_id"]), ("ready", first["bundle_id"]), done)
        self.assertIn("set aside", done["message"])
        self.assertEqual(len([name for name in self.published() if name.startswith(app_analysis.QUARANTINE_PREFIX)]), 1)
        self.assertEqual(files(bundle), self.direct(capture, "direct", reference_lap=3, comparison_laps=[1]))
        # Once repaired, the identical selection is reused again without a new job.
        jobs = self.analyze_jobs()
        self.assertIsNone(self.choose(capture_id, 3, [1]).json["data"]["job"])
        self.assertEqual(self.analyze_jobs(), jobs)

    def test_restart_interrupting_a_selection_run_keeps_the_recording_analysed(self):
        _, capture_id, _ = self.analysed()
        final = self.finished(self.choose(capture_id, 3, [1]).json["data"]["job"]["id"])
        self.runtime.close()
        # The durable state a hard kill while the selection run was analysing leaves behind.
        crashed = {**final, "state": "analysing", "bundle_id": None}
        with closing(sqlite3.connect(self.runtime.database)) as db, db:
            db.execute("UPDATE jobs SET state=?, snapshot=? WHERE id=?", ("analysing", json.dumps(crashed), final["id"]))
        self.open()
        self.assertEqual(self.job(final["id"])["state"], "interrupted")
        self.assertEqual(rows(self.runtime.database, "SELECT analysis_state FROM captures WHERE id=?", capture_id),
                         [("ready",)])
        self.assertEqual(self.laps(capture_id).status_code, 200)

    # -- corrupt published result (Task 5 review CF1) --------------------------------

    def test_corrupt_published_result_is_set_aside_and_republished(self):
        write_laps(self.runtime.captures / "tt.f1cap")
        capture_id = self.verified()
        with patch.object(app_analysis, "_import", side_effect=OSError("crash stand-in")):
            final = self.finished(self.post(f"/api/app/v1/captures/{capture_id}/analyze",
                                             {"request_id": uuid.uuid4().hex}).json["data"]["job"]["id"])
        bundle = app_analysis.bundle_root(self.runtime) / final["bundle_id"]
        (bundle / "report.md").write_text("tampered")
        self.runtime.close()
        crashed = {**final, "state": "finishing", "pending_import": False}
        with closing(sqlite3.connect(self.runtime.database)) as db, db:
            db.execute("UPDATE jobs SET state=?, snapshot=? WHERE id=?", ("finishing", json.dumps(crashed), final["id"]))
        self.open()
        self.assertEqual(self.job(final["id"])["state"], "failed")
        # Analysing again reaches the same deterministic identity; the damaged copy is set aside, not deleted.
        again = self.post(f"/api/app/v1/captures/{capture_id}/analyze", {"request_id": uuid.uuid4().hex})
        self.assertEqual(again.status_code, 202, again.text)
        done = self.finished(again.json["data"]["job"]["id"])
        self.assertEqual((done["state"], done["bundle_id"]), ("ready", final["bundle_id"]), done)
        self.assertIn("set aside", done["message"])
        quarantined = [name for name in self.published() if name.startswith(app_analysis.QUARANTINE_PREFIX)]
        self.assertEqual(len(quarantined), 1)
        self.assertEqual((app_analysis.bundle_root(self.runtime) / quarantined[0] / "report.md").read_text(),
                         "tampered")
        self.assertEqual(files(bundle), self.direct(self.runtime.captures / "tt.f1cap", "direct"))
        self.assertEqual(rows(self.runtime.library_database, "SELECT bundle_id FROM bundles"),
                         [(final["bundle_id"],)])
        self.assertEqual(self.laps(capture_id).status_code, 200)


if __name__ == "__main__":
    unittest.main()
