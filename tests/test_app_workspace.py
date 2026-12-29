"""The analysis page: one compared lap at a time, where it lost time, and its chart data."""

import json
import os
import re
import tempfile
import unittest
import uuid
from html.parser import HTMLParser
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from f1_telemetry import app_analysis
from f1_telemetry.app_runtime import TERMINAL, AppError, RecordingRuntime
from tests.test_app_lap_selection import write_laps
from tests.test_app_runtime import free_port, wait_for


class Node:
    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.parent, self.children, self.parts = tag, attrs, parent, [], []

    @property
    def text(self):
        return " ".join("".join(self.parts).split())

    def all(self, tag=None, **wanted):
        found = []
        for child in self.children:
            if (tag is None or child.tag == tag) and all(
                    child.attrs.get(key.replace("_", "-")) == value if value is not True
                    else key.replace("_", "-") in child.attrs for key, value in wanted.items()):
                found.append(child)
            found.extend(child.all(tag, **wanted))
        return found

    def one(self, tag=None, **wanted):
        found = self.all(tag, **wanted)
        assert len(found) == 1, (tag, wanted, len(found))
        return found[0]

    def cells(self):
        return [[cell.text for cell in row.children if cell.tag in ("th", "td")] for row in self.all("tr")]


class Tree(HTMLParser):
    """A small DOM: every element keeps its full text, so a test reads what a person reads."""

    VOID = {"meta", "link", "img", "br", "input", "hr", "source"}

    def __init__(self, text):
        super().__init__()
        self.root = self.current = Node("#root", {}, None)
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        node = Node(tag, dict(attrs), self.current)
        self.current.children.append(node)
        if tag not in self.VOID:
            self.current = node

    def handle_endtag(self, tag):
        node = self.current
        while node is not None and node.tag != tag:
            node = node.parent
        if node is not None and node.parent is not None:
            self.current = node.parent

    def handle_data(self, data):
        node = self.current
        while node is not None:
            node.parts.append(data)
            node = node.parent


class WorkspaceCase(unittest.TestCase):
    """An app with a temporary data root; helpers analyse recordings and read the workspace."""

    def setUp(self):
        from f1_telemetry.local_app import create_app
        self.temp = tempfile.TemporaryDirectory(prefix="t7-workspace-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        holding = patch.dict(os.environ, {app_analysis.TEST_HOLD_ENV: str(self.root / "hold")})
        holding.start()
        self.addCleanup(holding.stop)
        self.runtime = RecordingRuntime(self.root / "data", udp_port=free_port())
        self.addCleanup(self.runtime.close)
        self.client = create_app(self.runtime).test_client()
        token = re.search(r'name="csrf-token" content="([^"]+)"', self.client.get("/sessions").text)[1]
        self.headers = {"Origin": "http://localhost", "X-CSRF-Token": token}

    def run_job(self, path, payload):
        job = self.client.post(path, headers=self.headers, json=payload).json["data"]["job"]
        return wait_for(lambda: (now := self.client.get(f"/api/app/v1/jobs/{job['id']}").json["data"]["job"])
                        and now["state"] in TERMINAL and now, timeout=20)

    def analysed(self, name="monza.f1cap", **laps):
        write_laps(self.runtime.captures / name, **laps)
        captures = self.client.get("/api/app/v1/captures").json["data"]["captures"]
        capture_id = next(item["id"] for item in captures if item["basename"] == name)
        for action in ("verify", "analyze"):
            final = self.run_job(f"/api/app/v1/captures/{capture_id}/{action}", {"request_id": uuid.uuid4().hex})
        self.assertEqual(final["state"], "ready", final)
        return capture_id, final["bundle_id"]

    def document(self, bundle_id):
        path = app_analysis.bundle_root(self.runtime) / bundle_id / "analysis.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def workspace(self, bundle_id, query=""):
        response = self.client.get(f"/workspace/{bundle_id}{query}")
        self.assertEqual(response.status_code, 200, response.text)
        return response, Tree(response.text).root

    def imported(self):
        """A result on a calibrated layout, imported without its recording."""
        from f1_telemetry.library import import_bundles
        from tests.test_library import write_fixture
        bundle = write_fixture(self.root / "fixtures", "imported")
        import_bundles(self.runtime.library_database, [bundle])
        return bundle, json.loads((bundle / "bundle.json").read_text())["bundle_id"]


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class WorkspaceTests(WorkspaceCase):
    def test_lap_tabs_and_sectors_equal_the_bundle(self):
        _, bundle_id = self.analysed()
        document = self.document(bundle_id)
        comparisons = {item["comparison_lap"]: item for item in document["comparisons"]}
        _, page = self.workspace(bundle_id)
        tabs = page.one("nav", id="workspace-laps")
        self.assertEqual([(link.attrs["href"], link.text) for link in tabs.all("a")],
                         [(f"/workspace/{bundle_id}?lap={lap}", f"Lap {lap} {comparisons[lap]['official_delta_s']:+.3f} s")
                          for lap in sorted(comparisons)])
        self.assertIn("against lap 2, 0:03.000", tabs.text)
        # Without a choice the closest lap opens (3: +0.100 s, 1: +0.200 s), as in the report.
        self.assertEqual([link.attrs["data-lap"] for link in tabs.all("a", aria_current="page")], ["3"])
        for lap in comparisons:
            _, page = self.workspace(bundle_id, f"?lap={lap}")
            self.assertEqual([link.attrs["data-lap"] for link in page.all("a", aria_current="page")
                              if "data-lap" in link.attrs], [str(lap)])
            self.assertEqual([value.text for value in page.one("dl", **{"class": "sectors"}).all("dd")],
                             [f"{value:+.3f} s" for value in comparisons[lap]["sector_deltas_s"]])
            self.assertEqual(page.one("div", id="analysis").attrs["data-traces"],
                             f"/api/app/v1/workspace/{bundle_id}/traces?lap={lap}")

    def test_a_lap_outside_the_analysis_is_not_found(self):
        _, bundle_id = self.analysed()
        for lap in ("2", "4", "9", "", "x", "-1", "1.0", "+1", "\u0661", "1" * 40):
            for path in (f"/workspace/{bundle_id}", f"/api/app/v1/workspace/{bundle_id}/traces"):
                with self.subTest(lap=lap, path=path):
                    self.assertEqual(self.client.get(path, query_string={"lap": lap}).status_code, 404)

    def test_identity_and_the_few_controls(self):
        capture_id, bundle_id = self.analysed()
        self.client.post(f"/api/app/v1/captures/{capture_id}/name", headers=self.headers,
                         json={"display_name": "Monza evening run"})
        response, page = self.workspace(bundle_id)
        self.assertEqual(page.one("h1").text, "Monza evening run")
        actions = page.one("nav", aria_label="Analysis")
        self.assertEqual([(link.text, link.attrs["href"]) for link in actions.all("a")], [
            ("Change laps", f"/analysis/{capture_id}?reference=2&compare=1,3"),
            ("All lap data", f"/sessions/{bundle_id}"),
            ("Download report", f"/artifacts/{bundle_id}/report.html")])
        # The page never carries the mutation token, frames nothing and runs under the app's own policy.
        self.assertEqual(page.all("meta", name="csrf-token"), [])
        self.assertEqual(page.all("iframe"), [])
        from f1_telemetry.local_app import APP_CSP
        self.assertEqual(response.headers["Content-Security-Policy"], APP_CSP)

    def test_chart_data_is_the_reports_own_and_stays_unchanged(self):
        _, bundle_id = self.analysed()
        report = (app_analysis.bundle_root(self.runtime) / bundle_id / "report.html").read_text(encoding="utf-8")
        stored = json.loads(re.search(r'<script id="report-data" type="application/json">(.*?)</script>', report, re.S)[1])
        for comparison in stored["traces"]["comparisons"]:
            response = self.client.get(f"/api/app/v1/workspace/{bundle_id}/traces?lap={comparison['lap_number']}")
            self.assertEqual(response.status_code, 200)
            data = response.json["data"]
            self.assertEqual(data["distance_m"], stored["traces"]["distance_m"])
            for side, source in (("reference", stored["traces"]["reference"]), ("comparison", comparison)):
                self.assertEqual(data[side], {key: source[key] for key in data[side]})
            self.assertIn("delta_s", data["comparison"])
            # No motion and no corner catalog in this recording: said as absent, not as an empty track.
            self.assertIsNone(data["line"])
            self.assertEqual(data["turns"], [])
        self.assertEqual(self.client.get(f"/api/app/v1/workspace/{'0' * 64}/traces").status_code, 404)
        self.assertEqual(self.client.get("/api/app/v1/workspace/nope/traces").status_code, 404)

    def test_a_report_without_chart_data_is_explained(self):
        _, bundle_id = self.analysed()
        for report in (b"<html></html>", b'<script id="report-data" type="application/json">{"traces"</script>',
                       b'<script id="report-data" type="application/json">{}</script>'):
            with self.subTest(report=report), patch("f1_telemetry.local_app._artifact_bytes", return_value=report):
                response = self.client.get(f"/api/app/v1/workspace/{bundle_id}/traces")
                self.assertEqual(response.status_code, 404)
                self.assertIn("holds no chart data", response.json["error"]["message"])

    def test_frame_document_keeps_the_restrictive_artifact_policy(self):
        _, bundle_id = self.analysed()
        framed = self.client.get(f"/artifacts/{bundle_id}/report.html?embed=1",
                                 headers={"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin"})
        policy = framed.headers["Content-Security-Policy"]
        self.assertTrue(policy.startswith("sandbox allow-scripts allow-downloads;"), policy)
        for directive in ("default-src 'none'", "connect-src 'none'", "form-action 'none'", "frame-ancestors 'self'"):
            self.assertIn(directive, policy)
        self.assertNotIn("allow-same-origin", policy)
        self.assertNotIn("Content-Disposition", framed.headers)
        self.assertNotIn("csrf", framed.text.lower())
        # The offline download is the same verified bytes, served as an attachment.
        download = self.client.get(f"/artifacts/{bundle_id}/report.html")
        self.assertEqual(download.headers["Content-Disposition"], 'attachment; filename="report.html"')
        self.assertEqual(download.data, framed.data)
        # An opaque-origin frame has no authority: a mutation with Origin "null" is refused.
        refused = self.client.post("/api/app/v1/record", headers={**self.headers, "Origin": "null"},
                                   json={"request_id": uuid.uuid4().hex})
        self.assertEqual(refused.status_code, 403)

    def test_missing_map_and_corner_names_are_said(self):
        _, bundle_id = self.analysed()
        self.assertEqual(self.document(bundle_id)["motion"]["status"], "unavailable")
        _, page = self.workspace(bundle_id)
        self.assertEqual(page.one("p", id="workspace-missing").text, "No track map or corner names for this recording.")

    def test_a_chosen_selection_has_its_own_page(self):
        capture_id, default_id = self.analysed()
        final = self.run_job(f"/api/app/v1/captures/{capture_id}/analyze",
                             {"request_id": uuid.uuid4().hex, "reference_lap": 3, "comparison_laps": [1]})
        self.assertEqual(final["state"], "ready", final)
        self.assertNotEqual(final["bundle_id"], default_id)
        response, page = self.workspace(final["bundle_id"])
        delta = self.document(final["bundle_id"])["comparisons"][0]["official_delta_s"]
        self.assertEqual([link.text for link in page.one("nav", id="workspace-laps").all("a")], [f"Lap 1 {delta:+.3f} s"])
        self.assertIn(f"/analysis/{capture_id}?reference=3&amp;compare=1", response.text)

    def test_result_without_an_app_recording_cannot_change_laps(self):
        _, bundle_id = self.imported()
        response, _ = self.workspace(bundle_id)
        self.assertNotIn("Change laps", response.text)
        # This fixture has a matching corner catalog, so corner names are not reported missing.
        self.assertNotIn("corner names", response.text)

    def test_unreadable_app_storage_omits_the_recording_instead_of_failing(self):
        capture_id, bundle_id = self.analysed()
        self.client.post(f"/api/app/v1/captures/{capture_id}/name", headers=self.headers,
                         json={"display_name": "Private title"})
        with patch.object(self.runtime, "_connect", side_effect=AppError("The data directory is unavailable.", 503)):
            response, page = self.workspace(bundle_id)
        self.assertEqual(page.one("h1").text, "monza")
        self.assertNotIn("Private title", response.text)
        self.assertNotIn("Change laps", response.text)

    def test_a_result_without_compared_laps_says_so(self):
        _, bundle_id = self.analysed()
        with patch("f1_telemetry.library_service.LibraryService.list_comparisons", return_value=()):
            response, page = self.workspace(bundle_id)
        self.assertIn("This analysis has no compared laps.", response.text)
        self.assertEqual(page.all("div", id="analysis"), [])

    def test_unknown_or_malformed_results_are_not_found(self):
        self.assertEqual(self.client.get("/workspace/" + "0" * 64).status_code, 404)
        self.assertEqual(self.client.get("/workspace/not-a-digest").status_code, 404)
        self.assertEqual(self.client.get("/workspace/" + "A" * 64).status_code, 404)


if __name__ == "__main__":
    unittest.main()
