"""Lasting analysis outcomes: deterministic engine refusals and an unreadable Recordings folder."""

import os
import unittest
from importlib.util import find_spec
from unittest.mock import patch

from f1_telemetry import app_analysis
from f1_telemetry.app_inventory import CaptureInventory
from tests import test_app_analysis as analysis_tests
from tests.test_app_analysis import write_time_trial
from tests.test_app_inventory import write_capture
from tests.test_capture_inventory import session_packet as inventory_session_packet

NO_TELEMETRY = "capture has no normalized player samples"


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class LastingOutcomeTests(unittest.TestCase):
    # The same isolated app harness as the analysis API tests (temporary data root, test client).
    setUp, open, restart, listing, items, post, job, finished, verified, analyse, started, capture_state, \
        published, library_bundles, staging = (getattr(analysis_tests.AnalysisApiTests, name) for name in (
            "setUp", "open", "restart", "listing", "items", "post", "job", "finished", "verified", "analyse",
            "started", "capture_state", "published", "library_bundles", "staging"))

    def no_telemetry(self):
        write_capture(self.runtime.captures / "empty.f1cap", [inventory_session_packet(mode=18)])
        return self.verified("empty.f1cap")

    def test_no_lap_telemetry_is_a_lasting_reason_not_a_retryable_failure(self):
        capture_id = self.no_telemetry()
        final = self.finished(self.started(capture_id)["id"])
        self.assertEqual(final["state"], "no_laps")
        self.assertIn("no lap telemetry", final["message"])
        self.assertEqual((self.published(), self.library_bundles(), self.staging()), ([], [], []))
        # The reason survives a reload and a restart; there is nothing to retry.
        for reopen in (False, True):
            if reopen:
                self.restart()
            item = self.items()["empty.f1cap"]
            self.assertEqual((item["analysis"], item["analysis_note"], item["can_analyse"]),
                             ("no_laps", "No lap telemetry recorded", False))
        # The API refuses a retry with the same reason instead of failing again.
        refused = self.analyse(capture_id)
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("no lap telemetry", refused.json["error"]["message"])
        # The lap selection page explains the reason instead of asking for a first analysis.
        laps = self.client.get(f"/api/app/v1/captures/{capture_id}/laps")
        self.assertEqual(laps.status_code, 409, laps.text)
        self.assertIn("no lap telemetry", laps.json["error"]["message"])

    def test_reason_is_tied_to_the_verified_bytes(self):
        capture_id = self.no_telemetry()
        self.finished(self.started(capture_id)["id"])
        state = self.capture_state(capture_id)
        version = app_analysis._algorithm_version()
        self.assertTrue(state.startswith(f"rejected:{version}:no_lap_telemetry:"), state)
        # A different verified file under the same registry row is not labelled by an old reason.
        row = {"analysis_state": state, "sha256": "0" * 64, "status": "verified", "support": "time_trial",
               "state": "saved", "id": capture_id, "basename": "empty.f1cap", "display_name": None,
               "archived": 0, "created_unix_ns": None, "observed_duration_ns": None, "track_id": None,
               "track_length_m": None, "records": 1, "verified_at": 1.0, "reason": None}
        item = CaptureInventory._describe(row, None, False, False, {})
        self.assertEqual((item["analysis"], item["can_analyse"]), ("unanalysed", True))

    def test_reason_is_tied_to_the_engine_version(self):
        capture_id = self.no_telemetry()
        self.finished(self.started(capture_id)["id"])
        state = self.capture_state(capture_id)
        item = self.items()["empty.f1cap"]
        self.assertEqual((item["analysis"], item["can_analyse"]), ("no_laps", False))
        # After an engine version change the old refusal no longer applies: analysable again.
        with patch.object(app_analysis, "_algorithm_version", return_value="9.9.9"):
            item = self.items()["empty.f1cap"]
            self.assertEqual((item["analysis"], item["analysis_note"], item["can_analyse"]),
                             ("unanalysed", None, True))
            self.assertIsNone(app_analysis.rejection(state, state.rsplit(":", 1)[1]))
        # The earlier three-part format (no engine version) and malformed values are not lasting.
        digest = state.rsplit(":", 1)[1]
        for stale in (f"rejected:no_lap_telemetry:{digest}", "rejected", "rejected:::", f"{state}:extra"):
            self.assertIsNone(app_analysis.rejection(stale, digest), stale)
        self.assertIsNotNone(app_analysis.rejection(state, digest))

    def test_known_refusals_are_classified_and_unknown_ones_stay_retryable(self):
        lasting = {
            NO_TELEMETRY: "no_laps",
            "capture has no player Session History packet": "no_laps",
            "no eligible comparison within a complete condition cohort; explicitly select both laps "
            "and pass --allow-cross-context": "no_laps",
            "capture has no Session packet for the player session": "unsupported",
            "session type 1 is practice, not requested time-trial": "unsupported",
            "lap 3 has too few usable samples": "unsupported",
            "lap 2 trace ends at 4210.5 m, before the finish": "unsupported",
            "lap 2 finish delta differs from the official lap-time difference": "unsupported",
        }
        for detail, outcome in lasting.items():
            with self.subTest(detail=detail):
                code = app_analysis.rejection_code(detail)
                self.assertIsNotNone(code)
                self.assertEqual(app_analysis.REJECTIONS[code].outcome, outcome)
        for detail in ("something unexpected", "", "lap 3 is officially invalid"):
            self.assertIsNone(app_analysis.rejection_code(detail))

    def test_genuine_failures_stay_retryable(self):
        write_time_trial(self.runtime.captures / "tt.f1cap")
        capture_id = self.verified("tt.f1cap")
        with patch.object(app_analysis, "_verified", side_effect=ValueError("broken")):
            final = self.finished(self.started(capture_id)["id"])
        self.assertEqual(final["state"], "failed")
        item = self.items()["tt.f1cap"]
        self.assertEqual((item["analysis"], item["analysis_note"], item["can_analyse"]), ("failed", None, True))

    @unittest.skipIf(os.geteuid() == 0, "permissions do not restrict root")
    def test_unreadable_recordings_folder_names_the_folder_and_its_permissions(self):
        self.runtime.captures.chmod(0o000)
        self.addCleanup(self.runtime.captures.chmod, 0o700)
        result = self.client.get("/api/app/v1/captures")
        self.assertEqual(result.status_code, 503, result.text)
        message = result.json["error"]["message"]
        self.assertIn("Recordings folder", message)
        self.assertIn("permissions", message)
        self.assertNotIn("operation storage", message)


if __name__ == "__main__":
    unittest.main()
