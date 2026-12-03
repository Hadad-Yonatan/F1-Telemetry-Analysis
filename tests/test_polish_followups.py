"""Fix 14P polish: busy wording, demo report disposition, typographic minus, 404s, demo index order, port note."""

import re
import tempfile
import threading
import unittest
import uuid
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from f1_telemetry import demo
from f1_telemetry.app_runtime import AppError, RecordingRuntime
from f1_telemetry.app_workspace import seconds
from tests.test_app_runtime import free_port, wait_for

MINUS = "−"


def real_temp(test):
    temp = tempfile.TemporaryDirectory(prefix="f1-fix14p-")
    test.addCleanup(temp.cleanup)
    return Path(temp.name).resolve()


class BusyWordingTests(unittest.TestCase):
    """A refused recording names only cancel places that really exist."""

    def setUp(self):
        self.runtime = RecordingRuntime(real_temp(self), udp_port=free_port(), connection_timeout=2)
        self.addCleanup(self.runtime.close)

    def refusal(self, kind):
        started = threading.Event()

        def work(job, stop, update):
            started.set()
            stop.wait(5)
            return "cancelled", "Cancelled.", None

        job = self.runtime.start_background(kind, uuid.uuid4().hex, None, {"state": "working"}, work)
        started.wait(2)
        try:
            with self.assertRaises(AppError) as raised:
                self.runtime.start("record", uuid.uuid4().hex)
            self.assertEqual(raised.exception.status, 409)
            return str(raised.exception)
        finally:
            self.runtime.stop(job["id"])
            wait_for(lambda: self.runtime.background_status() is None)

    def test_demo_cache_and_unknown_kinds_have_accurate_wording(self):
        cases = {
            "demo": ("synthetic demo is being built", "cancel it in Sessions or on the Demo page"),
            "demo-reset": ("synthetic demo data is being removed", "can’t be cancelled"),
            "clear_cache": ("analysis cache is being cleared from Settings", "can’t be cancelled"),
            "some_future_kind": ("Another operation is running", "Wait for it to finish."),
        }
        for kind, phrases in cases.items():
            with self.subTest(kind=kind):
                message = self.refusal(kind)
                for phrase in phrases:
                    self.assertIn(phrase, message)
                self.assertNotIn("verified or analysed", message)
        self.assertNotIn("cancel", self.refusal("some_future_kind").lower())


class SecondsFormatTests(unittest.TestCase):
    def test_negative_signed_seconds_use_a_typographic_minus(self):
        self.assertEqual(seconds(-0.632, signed=True), f"{MINUS}0.632 s")
        self.assertEqual(seconds(0.2, signed=True), "+0.200 s")
        self.assertEqual(seconds(-1.5), "-1.500 s")  # unsigned values are not deltas
        self.assertIsNone(seconds(None, signed=True))


@unittest.skipUnless(find_spec("flask"), "requires the optional library extra")
class DemoPageTests(unittest.TestCase):
    """One demo with a slow reference lap, so every comparison delta is negative."""

    @classmethod
    def setUpClass(cls):
        from f1_telemetry.library_service import LibraryService
        from f1_telemetry.local_app import create_app

        temp = tempfile.TemporaryDirectory(prefix="f1-fix14p-demo-")
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        cls.runtime = RecordingRuntime(root, udp_port=free_port(), connection_timeout=2)
        cls.addClassCleanup(cls.runtime.close)
        result = demo.build_demo(root, reference_lap=1, comparison_laps=(2, 3, 5))
        cls.bundle_id = result.bundle_id
        cls.comparisons = LibraryService(result.roots.library_database).list_comparisons(result.bundle_id)
        cls.client = create_app(cls.runtime).test_client()

    def test_workspace_laps_table_and_findings_use_a_typographic_minus(self):
        deltas = [item["official_delta_s"] for item in self.comparisons]
        self.assertTrue(deltas and all(value < 0 for value in deltas), deltas)
        page = self.client.get("/demo/workspace")
        self.assertEqual(page.status_code, 200)
        table = re.search(r'<table class="workspace-laps">.*?</table>', page.text, re.S)[0]
        for value in deltas:
            self.assertIn(f"{MINUS}{abs(value):.3f} s", table)
            self.assertNotIn(f"{value:+.3f} s", page.text)

    def test_demo_report_view_follows_the_real_artifact_rule(self):
        url = f"/demo/artifacts/{self.bundle_id}/report.html"
        inline = {
            "frame": {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin"},
            "new tab from the app": {"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "same-origin"},
            "typed URL": {"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "none"},
            "no fetch metadata": {},
        }
        attachment = {
            "download link": ("", {"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "same-origin"}),
            "another site": ("?embed=1", {"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "cross-site"}),
            "a sibling site": ("?embed=1", {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-site"}),
            "not a document": ("?embed=1", {"Sec-Fetch-Dest": "object", "Sec-Fetch-Site": "same-origin"}),
            "other embed value": ("?embed=yes", {"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "same-origin"}),
        }
        cases = [(name, "?embed=1", headers, None) for name, headers in inline.items()]
        cases += [(name, query, headers, 'attachment; filename="synthetic-demo-report.html"')
                  for name, (query, headers) in attachment.items()]
        for name, query, headers, disposition in cases:
            with self.subTest(name):
                response = self.client.get(url + query, headers=headers)
                self.assertEqual(response.status_code, 200)
                policy = response.headers["Content-Security-Policy"]
                self.assertTrue(policy.startswith("sandbox allow-scripts allow-downloads;"), policy)
                self.assertNotIn("allow-same-origin", policy)
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(response.headers.get("Content-Disposition"), disposition)

    def test_malformed_ids_are_not_found_on_every_result_page(self):
        for path in ("/sessions/NOTHEX", "/sessions/" + "A" * 64, "/sessions/" + "0" * 64,
                     "/workspace/NOTHEX", "/analysis/NOTHEX"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)
        # The JSON API keeps its documented 400 for a malformed identifier.
        self.assertEqual(self.client.get("/api/v1/sessions/NOTHEX").status_code, 400)


class DemoReplacementOrderTests(unittest.TestCase):
    def test_new_demo_result_removes_the_old_index_before_old_result_folders(self):
        root = real_temp(self)
        first = demo.build_demo(root)
        roots = demo.demo_roots(root)
        removed = []
        original = demo._remove_tree

        def record(path):
            removed.append(Path(path))
            original(path)

        with patch.object(demo, "_remove_tree", record):
            second = demo.build_demo(root, reference_lap=1, comparison_laps=(2, 3, 5))
        self.assertNotEqual(first.bundle_id, second.bundle_id)
        old_folder = roots.analysis / first.bundle_id
        index_files = [Path(f"{roots.library_database}{suffix}") for suffix in ("", "-wal", "-shm", "-journal")]
        self.assertIn(old_folder, removed)
        for path in index_files:
            self.assertLess(removed.index(path), removed.index(old_folder), removed)
        self.assertFalse(old_folder.exists())


@unittest.skipUnless(find_spec("flask"), "requires the optional library extra")
class PortOverrideNoteTests(unittest.TestCase):
    def test_override_note_says_what_saving_does(self):
        from f1_telemetry.local_app import create_app

        runtime = RecordingRuntime(real_temp(self), udp_port=free_port(), connection_timeout=2)
        self.addCleanup(runtime.close)
        page = create_app(runtime).test_client().get("/settings").text
        note = re.search(r'<p class="fine" id="port-override">(.*?)</p>', page, re.S)[1]
        self.assertIn("switches this run to the new port right away", note)
        self.assertIn("Later starts use the saved port unless they are given the option again", note)
        self.assertNotIn("later starts without that option", note)


if __name__ == "__main__":
    unittest.main()
