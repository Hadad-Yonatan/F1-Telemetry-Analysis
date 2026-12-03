"""Fix 14F: busy wording for refused background jobs and the typographic minus in the session trend."""

import re
import tempfile
import threading
import unittest
import uuid
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from f1_telemetry.app_runtime import BUSY_BY_KIND, OTHER_BUSY, AppError, RecordingRuntime
from tests.test_app_runtime import free_port, wait_for


class BackgroundBusyWordingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="f1-fix14f-")
        self.addCleanup(temp.cleanup)
        self.runtime = RecordingRuntime(Path(temp.name).resolve() / "data", udp_port=free_port())
        self.addCleanup(self.runtime.close)

    def refusal(self, running, refused):
        started = threading.Event()

        def work(job, stop, update):
            started.set()
            stop.wait(20)
            return "cancelled", "Cancelled.", None

        job = self.runtime.start_background(running, uuid.uuid4().hex, None, {"state": "working"}, work)
        started.wait(2)
        try:
            with self.assertRaises(AppError) as raised:
                self.runtime.start_background(refused, uuid.uuid4().hex, None, {"state": "working"},
                                              lambda job, stop, update: ("completed", "done", None))
            self.assertEqual(raised.exception.status, 409)
            return str(raised.exception)
        finally:
            self.runtime.stop(job["id"])
            wait_for(lambda: self.runtime.background_status() is None)

    def test_refusal_names_the_running_kind(self):
        for running in ("verify", "analyze", "rebuild_index", "demo", "demo-reset", "clear_cache"):
            with self.subTest(running=running):
                message = self.refusal(running, "clear_cache" if running != "clear_cache" else "verify")
                self.assertEqual(message, BUSY_BY_KIND[running])
                if running not in ("verify", "analyze"):
                    self.assertNotIn("verified", message)
                    self.assertNotIn("analysed", message)

    def test_cache_clear_during_demo_build_names_the_demo(self):
        message = self.refusal("demo", "clear_cache")
        self.assertIn("synthetic demo is being built", message)
        self.assertIn("cancel it in Sessions or on the Demo page", message)

    def test_verify_and_analyse_keep_accurate_wording(self):
        self.assertEqual(self.refusal("verify", "analyze"),
                         "A recording is being verified. Wait for it to finish or cancel it in Sessions.")
        self.assertIn("A recording is being analysed. Wait for it to finish or cancel it in Sessions",
                      self.refusal("analyze", "verify"))

    def test_unknown_running_kind_names_no_cancel_place(self):
        message = self.refusal("some_future_kind", "verify")
        self.assertEqual(message, OTHER_BUSY)
        self.assertNotIn("cancel", message.lower())


@unittest.skipUnless(find_spec("flask"), "requires the optional library extra")
class SessionTrendMinusTests(unittest.TestCase):
    def test_negative_trend_uses_a_typographic_minus(self):
        from f1_telemetry.bundle import verify_bundle
        from f1_telemetry.library import import_bundles, init_library
        from f1_telemetry.library_service import LibraryService
        from f1_telemetry.library_web import create_app
        from tests.test_library import write_fixture

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        bundle = write_fixture(root, "bundle")
        bundle_id = verify_bundle(bundle).bundle_id
        database = root / "index.sqlite3"
        init_library(database)
        import_bundles(database, [bundle])
        client = create_app(database).test_client()
        self.assertIn("Trend: +0.250 s per eligible attempt.", client.get(f"/sessions/{bundle_id}").text)
        original = LibraryService.get_consistency

        def negative(service, identifier):
            consistency = original(service, identifier)
            consistency["trend"]["slope_s_per_attempt"] = -0.117
            return consistency

        with patch.object(LibraryService, "get_consistency", negative):
            page = client.get(f"/sessions/{bundle_id}").text
        self.assertIn("Trend: −0.117 s per eligible attempt.", page)
        self.assertIsNone(re.search(r"Trend: -", page))
        # The API keeps the plain number.
        self.assertEqual(client.get(f"/api/v1/sessions/{bundle_id}/consistency").json["data"]["trend"]
                         ["slope_s_per_attempt"], 0.25)


if __name__ == "__main__":
    unittest.main()
