"""Task 8: the workspace's findings repeat the analysis's own values, in plain language, with honest gaps."""

import json
import re
import unittest
from html.parser import HTMLParser
from importlib.util import find_spec
from unittest.mock import patch

from f1_telemetry import app_analysis
from f1_telemetry.app_runtime import AppError
from f1_telemetry.app_workspace import findings
from tests.test_app_workspace import WorkspaceCase

FRAGMENT = re.compile(r"^/artifacts/[0-9a-f]{64}/report\.html\?embed=1#comparison=(\d+)&region=(\d+)$")
METRES = re.compile(r"^Sector [123], \d+–\d+ m$")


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


def signed(value, unit):
    return f"{value:+.3f} {unit}".strip() if unit in ("s", "") else f"{value:+.1f} {unit}"


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class WorkspaceFindingsTests(WorkspaceCase):
    def tree(self, bundle_id):
        response, _ = self.workspace(bundle_id)
        return Tree(response.text).root

    def consistency(self, bundle_id):
        path = app_analysis.bundle_root(self.runtime) / bundle_id / "consistency.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_overview_and_ranked_regions_equal_the_bundle(self):
        _, bundle_id = self.analysed()
        page, document = self.tree(bundle_id), self.document(bundle_id)
        reference = document["selected_reference_lap"]
        # Sector differences: the bundle's official sector deltas, one row per compared lap.
        sectors = page.one("table", id="workspace-sectors").cells()
        self.assertEqual(sectors[0], ["Lap", "Sector 1", "Sector 2", "Sector 3"])
        self.assertEqual(sectors[1:], [[f"Lap {item['comparison_lap']}", *(f"{value:+.3f} s" for value in item["sector_deltas_s"])]
                                       for item in document["comparisons"]])
        for comparison in document["comparisons"]:
            lap = comparison["comparison_lap"]
            section = page.one("section", data_comparison_lap=str(lap))
            self.assertEqual(section.one("h3").text,
                             f"Lap {lap} against reference lap {reference} {comparison['official_delta_s']:+.3f} s")
            items = section.all("li", data_region_index=True)
            regions = comparison["loss_regions"]
            self.assertTrue(regions, "this recording loses time in one region per compared lap")
            # Largest loss first, ties in track order; each item is the bundle region it names.
            expected = sorted(range(len(regions)), key=lambda index: (-regions[index]["time_loss_s"], index))
            self.assertEqual([int(item.attrs["data-region-index"]) for item in items], expected)
            for item in items:
                index = int(item.attrs["data-region-index"])
                region = regions[index]
                self.assertEqual(item.one("span", data_loss=True).text, f"{region['time_loss_s']:+.3f} s")
                label = item.one("span", **{"class": "findings-region__label"}).text
                self.assertRegex(label, METRES)
                self.assertEqual(label, f"Sector {region['sector']}, {region['start_distance_m']:.0f}–"
                                        f"{region['end_distance_m']:.0f} m")
                link = item.one("a", data_chart_link=True)
                self.assertEqual(link.attrs["target"], "workspace-report")
                self.assertEqual(FRAGMENT.match(link.attrs["href"]).groups(), (str(lap), str(index)))
                evidence = region["evidence"]
                self.assertEqual(item.one("table").cells()[1:], [
                    ["Minimum speed", f"{evidence['reference_min_speed_kph']:.1f} km/h",
                     f"{evidence['comparison_min_speed_kph']:.1f} km/h",
                     f"{evidence['minimum_speed_difference_kph']:+.1f} km/h"],
                    ["Average throttle input", f"{evidence['reference_mean_throttle']:.3f}",
                     f"{evidence['comparison_mean_throttle']:.3f}", f"{evidence['mean_throttle_difference']:+.3f}"],
                    ["Average brake input", f"{evidence['reference_mean_brake']:.3f}",
                     f"{evidence['comparison_mean_brake']:.3f}", f"{evidence['mean_brake_difference']:+.3f}"],
                ])
                self.assertIn("Observed in the telemetry: " + "; ".join(evidence["labels"]) + ".", item.text)

    def test_deeper_evidence_equals_the_bundle(self):
        _, bundle_id = self.analysed()
        page, document, consistency = self.tree(bundle_id), self.document(bundle_id), self.consistency(bundle_id)
        for comparison in document["comparisons"]:
            lap, events = comparison["comparison_lap"], comparison["driving_events"]
            details = page.one("details", id=f"events-lap-{lap}")
            counts = {node.attrs["data-count"]: node.text for node in details.all("dd", data_count=True)}
            self.assertEqual(counts, {
                "reference": str(len(events["reference"])), "comparison": str(len(events["comparison"])),
                "matched": str(len(events["matches"])),
                "unmatched-reference": str(len(events["unmatched_reference_event_indices"])),
                "unmatched-comparison": str(len(events["unmatched_comparison_event_indices"]))})
            tables = details.all("table", data_match=True)
            self.assertEqual(len(tables), len(events["matches"]))
            for table, match in zip(tables, events["matches"]):
                reference = events["reference"][match["reference_event_index"]]
                compared = events["comparison"][match["comparison_event_index"]]
                rows = {row[0]: row[1:] for row in table.cells()[1:]}
                for name, key, unit in (("Braking starts at", "braking_start_distance_m", "m"),
                                        ("Braking distance", "braking_distance_m", "m"),
                                        ("Peak brake input", "peak_brake", ""),
                                        ("Minimum speed", "minimum_speed_kph", "km/h"),
                                        ("Coasting distance", "coast_distance_m", "m")):
                    fmt = (lambda value: f"{value:.3f}") if unit == "" else (lambda value, unit=unit: f"{value:.1f} {unit}")
                    self.assertEqual(rows[name], [fmt(reference[key]), fmt(compared[key]),
                                                  signed(match["differences"][key], unit)], name)
                # This fixture never returns to full throttle: the gap is stated, never zero-filled.
                self.assertIsNone(reference["throttle_reapplication_distance_m"])
                self.assertEqual(rows["Full throttle again at"], [
                    "Not available because no sustained full throttle was found before the event window ended.",
                    "Not available because no sustained full throttle was found before the event window ended.",
                    "Not available because at least one lap has no value."])
        section = page.one("details", id="consistency")
        self.assertEqual(consistency["status"], "available")
        self.assertIn(f"From {len(consistency['laps'])} eligible laps (1, 2, 3).", section.text)
        laps = len(consistency["laps"])
        expected = [["Lap time", str(laps), *(f"{consistency['lap_time_s'][key]:.3f} s"
                                               for key in ("median", "mad", "minimum", "maximum"))]]
        for number, sector in enumerate(consistency["sector_times_s"], 1):
            expected.append([f"Sector {number}", str(laps), *(f"{sector[key]:.3f} s"
                                                              for key in ("median", "mad", "minimum", "maximum"))])
        self.assertEqual(section.one("table", id="consistency-laps").cells()[1:], expected)
        # An uncalibrated layout: corner consistency is missing for a stated reason.
        self.assertEqual(consistency["corner_reason"], "no_catalog_track")
        self.assertEqual(section.one("p", id="consistency-corners-missing").text,
                         "Corner consistency not available because this track layout has no corner calibration, "
                         "so corners are not identified.")

    def test_fewer_than_three_laps_have_no_consistency_summary(self):
        _, bundle_id = self.analysed(times=(3000, 3100, 3300), invalid=(3,))
        self.assertEqual(self.consistency(bundle_id)["reason"], "fewer_than_three_eligible_laps")
        section = self.tree(bundle_id).one("details", id="consistency")
        self.assertEqual(section.one("p", id="consistency-missing").text,
                         "No consistency summary: it needs at least 3 eligible laps and this session has 2 eligible laps.")
        self.assertEqual(section.all("table"), [])

    def test_a_result_without_loss_regions_says_so(self):
        _, bundle_id = self.analysed(times=(3000, 3000, 3000), invalid=())
        document = self.document(bundle_id)
        self.assertTrue(document["comparisons"])
        self.assertTrue(all(not item["loss_regions"] for item in document["comparisons"]))
        page = self.tree(bundle_id)
        for comparison in document["comparisons"]:
            lap = comparison["comparison_lap"]
            section = page.one("section", data_comparison_lap=str(lap))
            self.assertEqual(section.one("p", data_no_regions=True).text,
                             f"No loss regions met the analysis thresholds for lap {lap}: no single stretch of the lap "
                             "lost enough time to be listed.")
        self.assertEqual(page.all("a", data_chart_link=True), [])
        self.assertEqual(page.all("p", id="findings-no-links"), [])

    def test_a_calibrated_layout_names_corners_and_keeps_distances(self):
        from f1_telemetry.library import import_bundles
        from tests.test_library import write_fixture
        bundle = write_fixture(self.root / "fixtures", "imported")
        import_bundles(self.runtime.library_database, [bundle])
        bundle_id = json.loads((bundle / "bundle.json").read_text())["bundle_id"]
        page = self.tree(bundle_id)
        document = json.loads((bundle / "analysis.json").read_text())
        for comparison in document["comparisons"]:
            items = page.one("section", data_comparison_lap=str(comparison["comparison_lap"])).all("li", data_region_index=True)
            self.assertEqual(len(items), len(comparison["loss_regions"]))
            for item in items:
                region = comparison["loss_regions"][int(item.attrs["data-region-index"])]
                # The same label the report and text summary use for this corner complex.
                self.assertEqual(item.one("span", **{"class": "findings-region__label"}).text, "Test Chicane (T1-T2)")
                self.assertEqual(item.one("span", data_range=True).text,
                                 f"{region['start_distance_m']:.0f}–{region['end_distance_m']:.0f} m")
        consistency = json.loads((bundle / "consistency.json").read_text())
        section = page.one("details", id="consistency")
        for corner in consistency["corners"]:
            label = f"T{corner['turn_number']} {corner['display_name']}"
            table = section.one("table", data_corner=label)
            samples = len(corner["samples"])
            self.assertEqual(table.cells()[1], ["Time through the corner", str(samples), *(
                f"{corner['duration_s'][key]:.3f} s" for key in ("median", "mad", "minimum", "maximum"))])
            self.assertEqual(corner["event_reason"], "requires_one_complete_event_per_eligible_lap")
            self.assertIn(f"{label} · one complete braking event on 0 of {samples} laps", table.text)
        self.assertIn("Event values not available because every eligible lap needs exactly one complete braking "
                      "event at this corner.", section.text)

    def test_recording_note_matches_why_laps_cannot_be_changed(self):
        _, bundle_id = self.analysed()
        # Found, with comparisons: laps can be changed, so there is no note.
        page = self.tree(bundle_id)
        self.assertEqual(page.all("li", id="workspace-recording"), [])
        # Found, but no compared laps: the reason is the missing comparisons, not the recording.
        with patch("f1_telemetry.library_service.LibraryService.list_comparisons", return_value=()):
            response = self.client.get(f"/workspace/{bundle_id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Tree(response.text).root.one("li", id="workspace-recording").text,
                         "This result has no compared laps, so there is no lap selection to change.")
        self.assertNotIn("not linked to a verified recording", response.text)

    def test_unreadable_app_storage_omits_the_recording_instead_of_failing(self):
        capture_id, bundle_id = self.analysed()
        self.client.post(f"/api/app/v1/captures/{capture_id}/name", headers=self.headers,
                         json={"display_name": "Private title"})
        with patch.object(self.runtime, "_connect", side_effect=AppError("The data directory is unavailable.", 503)):
            response = self.client.get(f"/workspace/{bundle_id}")
        self.assertEqual(response.status_code, 200, response.text)
        page = Tree(response.text).root
        self.assertEqual(page.one("h1").text, "monza.f1cap")
        self.assertNotIn("Private title", response.text)
        self.assertNotIn("Change laps", response.text)
        self.assertEqual(page.one("li", id="workspace-recording").text,
                         "The app’s recording list couldn’t be read, so this result’s recording isn’t shown and its "
                         "laps can’t be changed here.")
        self.assertEqual(len(page.all("iframe")), 1)

    def test_an_older_report_gets_no_chart_links(self):
        _, bundle_id = self.analysed()
        with patch("f1_telemetry.local_app.REPORT_NAVIGATION_MARKER", b"<meta name=absent>"):
            response = self.client.get(f"/workspace/{bundle_id}")
        page = Tree(response.text).root
        self.assertEqual(page.all("a", data_chart_link=True), [])
        # Re-analysing the same laps reuses the same verified result, so the page never promises that.
        self.assertEqual(page.one("p", id="findings-no-links").text,
                         "Chart links appear on results created after this update; choosing a different lap selection "
                         "creates one. Meanwhile, use the report’s own Loss regions list to zoom the charts.")
        self.assertNotIn("again", page.one("p", id="findings-no-links").text)
        # The regions themselves are still listed with their values.
        self.assertTrue(page.all("li", data_region_index=True))

    def test_new_reports_read_the_region_fragment(self):
        _, bundle_id = self.analysed()
        report = (app_analysis.bundle_root(self.runtime) / bundle_id / "report.html").read_text(encoding="utf-8")
        self.assertIn('<meta name="f1-report-navigation" content="fragment-v1">', report)
        self.assertIn('window.addEventListener("hashchange", showFragment);', report)


class FindingsViewModelTests(unittest.TestCase):
    """The view model alone: ordering and missing evidence without a running app."""

    @staticmethod
    def region(loss, start):
        return {"sector": 1, "start_distance_m": start, "end_distance_m": start + 50, "time_loss_s": loss,
                "corner_context": None, "evidence": {"labels": []}}

    def test_regions_rank_by_loss_and_keep_their_report_index(self):
        comparison = {"comparison_lap": 4, "reference_lap": 2, "official_delta_s": 0.6, "sector_deltas_s": [0.1, 0.2, 0.3],
                      "loss_regions": [self.region(0.1, 0), self.region(0.3, 100), self.region(0.3, 200)],
                      "driving_events": None}
        result = findings([comparison], None, None, lambda lap, index: f"#comparison={lap}&region={index}")
        regions = result["comparisons"][0]["regions"]
        self.assertEqual([item["index"] for item in regions], [1, 2, 0])
        self.assertEqual([item["chart_link"] for item in regions],
                         ["#comparison=4&region=1", "#comparison=4&region=2", "#comparison=4&region=0"])
        self.assertEqual([item["loss"] for item in regions], ["+0.300 s", "+0.300 s", "+0.100 s"])
        self.assertFalse(result["calibrated"])
        # Older results may lack event or consistency data: each gap is stated, nothing is zero-filled.
        self.assertEqual(result["comparisons"][0]["events"]["missing"],
                         "Driving events are not available because this result has no driving-event data.")
        self.assertEqual(result["consistency"]["missing"], "No consistency summary: this result has no consistency data.")

    def test_region_distances_read_in_whole_metres_without_changing_values(self):
        region = dict(self.region(0.25, 1825.0), end_distance_m=2100.0)
        odd = dict(self.region(0.125, 400.4), end_distance_m=525.6)
        comparison = {"comparison_lap": 4, "reference_lap": 2, "official_delta_s": 0.6, "sector_deltas_s": [],
                      "loss_regions": [region, odd], "driving_events": None}
        regions = findings([comparison], None, None, lambda lap, index: None)["comparisons"][0]["regions"]
        self.assertEqual([item["label"] for item in regions], ["Sector 1, 1825–2100 m", "Sector 1, 400–526 m"])
        self.assertEqual([item["range"] for item in regions], ["1825–2100 m", "400–526 m"])
        self.assertEqual([item["loss"] for item in regions], ["+0.250 s", "+0.125 s"])
        self.assertEqual((odd["start_distance_m"], odd["end_distance_m"]), (400.4, 525.6))

    def test_unknown_reasons_are_quoted_not_guessed(self):
        result = findings([], {"status": "unavailable", "reason": "future_reason", "laps": []}, None, lambda *_: None)
        self.assertEqual(result["consistency"]["missing"],
                         "No consistency summary: the analysis reported “future_reason”.")

    def test_corner_event_summaries_keep_count_median_and_mad(self):
        distribution = {"minimum": 10.0, "maximum": 14.0, "median": 12.0, "mad": 1.0}
        consistency = {
            "status": "available", "laps": [{"lap_number": n} for n in (1, 2, 3)],
            "lap_time_s": {"minimum": 80.0, "maximum": 81.0, "median": 80.5, "mad": 0.25}, "sector_times_s": [],
            "corner_status": "available",
            "corners": [{"turn_number": 1, "display_name": "First", "duration_s": distribution,
                         "samples": [{"event_status": "complete"}] * 3, "event_status": "available",
                         "event_summaries": [{"metric": "braking_start_distance", "distribution": distribution},
                                             {"metric": "minimum_speed_kph", "distribution": distribution},
                                             {"metric": "peak_brake", "distribution": distribution}]}],
        }
        corner = findings([], consistency, None, lambda *_: None)["consistency"]["corners"][0]
        self.assertEqual((corner["complete_events"], corner["laps"], corner["missing"]), (3, 3, None))
        self.assertEqual([(row["name"], row["count"], row["median"], row["mad"]) for row in corner["metrics"]], [
            ("Braking starts at", 3, "12.0 m", "1.0 m"),
            ("Minimum speed", 3, "12.0 km/h", "1.0 km/h"),
            ("Peak brake input", 3, "12.000", "1.000"),
        ])


if __name__ == "__main__":
    unittest.main()
