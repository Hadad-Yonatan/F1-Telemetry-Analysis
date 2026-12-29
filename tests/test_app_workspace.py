"""The telemetry workspace: one analysis result with app controls around the sandboxed report."""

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
from f1_telemetry.app_runtime import TERMINAL, RecordingRuntime
from tests.test_app_lap_selection import write_laps
from tests.test_app_runtime import free_port, wait_for


class Page(HTMLParser):
    """Just enough structure to read the workspace like a browser would."""

    def __init__(self, text):
        super().__init__()
        self.elements, self.rows, self._row, self._cell = [], [], None, None
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.elements.append((tag, attrs))
        if tag == "tr" and "data-lap" in attrs:
            self._row = {"lap": int(attrs["data-lap"]), "role": attrs["data-role"], "cells": []}
            self.rows.append(self._row)
        elif tag in ("th", "td") and self._row is not None and "strip-cell" not in attrs.get("class", ""):
            self._cell = []  # the lap strip is a hidden picture of the ranked list, checked in test_app_lap_strip

    def handle_endtag(self, tag):
        if tag in ("th", "td") and self._cell is not None:
            self._row["cells"].append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr":
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)

    def find(self, tag, **wanted):
        return [attrs for name, attrs in self.elements if name == tag
                and all(attrs.get(key.replace("_", "-")) == value for key, value in wanted.items())]


def lap_time(milliseconds):
    minutes, remainder = divmod(milliseconds, 60_000)
    return f"{minutes}:{remainder / 1000:06.3f}"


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

    def workspace(self, bundle_id):
        response = self.client.get(f"/workspace/{bundle_id}")
        self.assertEqual(response.status_code, 200, response.text)
        return response, Page(response.text)


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class WorkspaceTests(WorkspaceCase):
    def test_canonical_lap_values_equal_the_bundle(self):
        capture_id, bundle_id = self.analysed()
        _, page = self.workspace(bundle_id)
        document = self.document(bundle_id)
        times = {lap["lap_number"]: lap["official_lap_time_ms"] for lap in document["lap_eligibility"]}
        reference = document["selected_reference_lap"]
        expected = [{"lap": reference, "role": "reference", "cells": [f"Lap {reference} Reference",
                                                                      lap_time(times[reference]), "—", "—", "—", "—"]}]
        for comparison in document["comparisons"]:
            lap = comparison["comparison_lap"]
            self.assertEqual(comparison["reference_lap"], reference)
            expected.append({"lap": lap, "role": "comparison", "cells": [
                f"Lap {lap} Compared", lap_time(times[lap]),
                *(f"{value:+.3f} s" for value in comparison["sector_deltas_s"]), f"{comparison['official_delta_s']:+.3f} s"]})
        self.assertEqual(page.rows, expected)
        # The default analysis: the fastest valid lap (2, 3.000 s) against the other valid laps.
        self.assertEqual([[row["cells"][1], row["cells"][-1]] for row in page.rows],
                         [["0:03.000", "—"], ["0:03.200", "+0.200 s"], ["0:03.100", "+0.100 s"]])
        facts = page.find("section", id="workspace-facts")[0]
        self.assertEqual((facts["data-reference-lap"], facts["data-comparison-laps"]), ("2", "1,3"))

    def test_identity_controls_and_isolated_frame(self):
        capture_id, bundle_id = self.analysed()
        self.client.post(f"/api/app/v1/captures/{capture_id}/name", headers=self.headers,
                         json={"display_name": "Monza evening run"})
        response, page = self.workspace(bundle_id)
        self.assertIn("<h1 id=\"workspace-title\">Monza evening run</h1>", response.text)
        self.assertIn("reference lap 2 against laps 1 and 3.", " ".join(response.text.split()))
        links = {attrs.get("href") for attrs in page.find("a")}
        self.assertIn(f"/sessions/{bundle_id}", links)
        self.assertIn(f"/analysis/{capture_id}?reference=2&compare=1,3", {link.replace("&amp;", "&") for link in links})
        download = page.find("a", download="report.html")
        self.assertEqual([item["href"] for item in download], [f"/artifacts/{bundle_id}/report.html"])
        frames = page.find("iframe")
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0]["sandbox"], "allow-scripts allow-downloads")
        self.assertEqual(frames[0]["src"], f"/artifacts/{bundle_id}/report.html?embed=1")
        # The workspace never carries the mutation token, and only same-origin frames are allowed.
        self.assertEqual(page.find("meta", name="csrf-token"), [])
        from f1_telemetry.local_app import APP_CSP
        self.assertEqual(response.headers["Content-Security-Policy"], APP_CSP + "; frame-src 'self'")
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])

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

    def test_missing_motion_and_corner_layout_are_explicit(self):
        _, bundle_id = self.analysed()
        # This recording has no motion packets: the bundle says so and so must the workspace.
        self.assertEqual(self.document(bundle_id)["motion"]["status"], "unavailable")
        response, _ = self.workspace(bundle_id)
        text = " ".join(response.text.split())
        self.assertIn("Track map unavailable: no usable reference timing-line anchor, so positions are lap distance "
                      "in metres.", text)
        self.assertIn("No shared valid motion samples", text)
        self.assertNotIn("Track map available", text)
        self.assertIn("No corner calibration for this track layout: loss regions are labelled by distance in metres.",
                      text)

    def test_a_chosen_selection_has_its_own_workspace(self):
        capture_id, default_id = self.analysed()
        final = self.run_job(f"/api/app/v1/captures/{capture_id}/analyze",
                             {"request_id": uuid.uuid4().hex, "reference_lap": 3, "comparison_laps": [1]})
        self.assertEqual(final["state"], "ready", final)
        self.assertNotEqual(final["bundle_id"], default_id)
        response, page = self.workspace(final["bundle_id"])
        self.assertEqual([(row["lap"], row["role"]) for row in page.rows], [(3, "reference"), (1, "comparison")])
        self.assertEqual(page.rows[1]["cells"][-1], f"{self.document(final['bundle_id'])['comparisons'][0]['official_delta_s']:+.3f} s")
        self.assertIn(f"/analysis/{capture_id}?reference=3&amp;compare=1", response.text)

    def test_result_without_an_app_recording_has_no_lap_change(self):
        from f1_telemetry.library import import_bundles
        from tests.test_library import write_fixture
        bundle = write_fixture(self.root / "fixtures", "imported")
        import_bundles(self.runtime.library_database, [bundle])
        bundle_id = json.loads((bundle / "bundle.json").read_text())["bundle_id"]
        response, page = self.workspace(bundle_id)
        self.assertNotIn("Change laps", response.text)
        self.assertIn("not linked to a verified recording in this app", response.text)
        # This fixture has a matching corner catalog, so no metre-only note is shown.
        self.assertNotIn("No corner calibration", response.text)
        self.assertEqual(len(page.find("iframe")), 1)

    def test_unknown_or_malformed_results_are_not_found(self):
        self.assertEqual(self.client.get("/workspace/" + "0" * 64).status_code, 404)
        self.assertEqual(self.client.get("/workspace/not-a-digest").status_code, 404)
        self.assertEqual(self.client.get("/workspace/" + "A" * 64).status_code, 404)


if __name__ == "__main__":
    unittest.main()
