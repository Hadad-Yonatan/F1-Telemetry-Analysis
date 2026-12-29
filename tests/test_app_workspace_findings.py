"""The losses on the analysis page repeat the analysis's own values, in plain words, with honest gaps."""

import json
import unittest
from importlib.util import find_spec
from unittest.mock import patch

from f1_telemetry import app_analysis
from f1_telemetry.app_workspace import _from_above, chart_data, findings
from tests.test_app_workspace import WorkspaceCase


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class WorkspaceLossTests(WorkspaceCase):
    def test_losses_equal_the_bundle_largest_first(self):
        _, bundle_id = self.analysed()
        for comparison in self.document(bundle_id)["comparisons"]:
            _, page = self.workspace(bundle_id, f"?lap={comparison['comparison_lap']}")
            regions = comparison["loss_regions"]
            self.assertTrue(regions, "this recording loses time in one stretch per compared lap")
            items = page.all("details", **{"class": "loss"})
            self.assertEqual([int(item.attrs["data-region-index"]) for item in items],
                             sorted(range(len(regions)), key=lambda index: (-regions[index]["time_loss_s"], index)))
            for item in items:
                region = regions[int(item.attrs["data-region-index"])]
                self.assertEqual(item.one("span", data_loss=True).text, f"{region['time_loss_s']:+.3f} s")
                self.assertEqual(item.one("span", **{"class": "loss__name"}).text,
                                 f"{region['start_distance_m']:.0f}–{region['end_distance_m']:.0f} m")
                self.assertEqual((float(item.attrs["data-start"]), float(item.attrs["data-end"])),
                                 (region["start_distance_m"], region["end_distance_m"]))
                for row in item.one("table").cells()[1:]:
                    self.assertEqual(len(row), 4)
                    self.assertNotIn("None", row)

    def test_five_losses_show_and_the_rest_wait(self):
        _, bundle_id = self.analysed()
        region = self.document(bundle_id)["comparisons"][0]["loss_regions"][0]
        many = [{**region, "time_loss_s": 0.1 * number, "start_distance_m": 100.0 * number, "end_distance_m": 100.0 * number + 50}
                for number in range(1, 8)]
        from f1_telemetry.library_service import LibraryService
        real = LibraryService.list_comparisons
        with patch.object(LibraryService, "list_comparisons",
                          lambda self, bundle: [{**item, "loss_regions": many} for item in real(self, bundle)]):
            _, page = self.workspace(bundle_id)
        folded = page.one("details", **{"class": "losses__more"})
        self.assertEqual(folded.all("summary")[0].text, "2 smaller losses")
        self.assertEqual([item.one("span", data_loss=True).text for item in folded.all("details", **{"class": "loss"})],
                         ["+0.200 s", "+0.100 s"])
        self.assertEqual(len(page.all("details", **{"class": "loss"})), 7)

    def test_no_losses_says_so(self):
        _, bundle_id = self.analysed(times=(3000, 3000, 3000), invalid=())
        self.assertTrue(all(not item["loss_regions"] for item in self.document(bundle_id)["comparisons"]))
        response, page = self.workspace(bundle_id)
        self.assertEqual(page.all("details", **{"class": "loss"}), [])
        self.assertIn("No single stretch lost enough time to list.", response.text)

    def test_a_calibrated_layout_names_corners(self):
        bundle, bundle_id = self.imported()
        document = json.loads((bundle / "analysis.json").read_text())
        for comparison in document["comparisons"]:
            _, page = self.workspace(bundle_id, f"?lap={comparison['comparison_lap']}")
            items = page.all("details", **{"class": "loss"})
            self.assertEqual(len(items), len(comparison["loss_regions"]))
            for item in items:
                self.assertTrue(item.one("span", **{"class": "loss__name"}).text.startswith("Test Chicane (T1-T2)"))
        turns = self.client.get(f"/api/app/v1/workspace/{bundle_id}/traces").json["data"]["turns"]
        self.assertEqual(turns, [{"number": turn["number"], "apex_m": turn["apex_distance_m"]}
                                 for turn in document["corner_catalog"]["selected_track"]["turns"]])

    def test_new_reports_read_the_region_fragment(self):
        _, bundle_id = self.analysed()
        report = (app_analysis.bundle_root(self.runtime) / bundle_id / "report.html").read_text(encoding="utf-8")
        self.assertIn('<meta name="f1-report-navigation" content="fragment-v1">', report)
        self.assertIn('window.addEventListener("hashchange", showFragment);', report)


class LossViewModelTests(unittest.TestCase):
    """The view model alone: ordering, wording and missing evidence without a running app."""

    @staticmethod
    def region(loss, start, **extra):
        return {"sector": 1, "start_distance_m": start, "end_distance_m": start + 50, "time_loss_s": loss,
                "corner_context": None, "evidence": {"labels": []}, **extra}

    def regions(self, *regions, events=None):
        comparison = {"comparison_lap": 4, "reference_lap": 2, "official_delta_s": 0.6,
                      "loss_regions": list(regions), "driving_events": events}
        return findings([comparison], None)["comparisons"][0]["regions"]

    def test_ranked_by_loss_with_ties_in_track_order(self):
        regions = self.regions(self.region(0.1, 0), self.region(0.3, 100), self.region(0.3, 200))
        self.assertEqual([item["index"] for item in regions], [1, 2, 0])
        self.assertEqual([item["loss"] for item in regions], ["+0.300 s", "+0.300 s", "+0.100 s"])

    def test_distances_read_in_whole_metres_without_changing_values(self):
        odd = dict(self.region(0.125, 400.4), end_distance_m=525.6)
        shown = self.regions(odd)[0]
        self.assertEqual((shown["range"], shown["start_m"], shown["end_m"]), ("400–526 m", 400.4, 525.6))

    def test_a_matched_braking_event_gives_its_own_figures_and_gaps(self):
        events = {
            "reference": [{"event_index": 3, "braking_start_distance_m": 712.4, "minimum_speed_kph": 81.6,
                           "throttle_reapplication_distance_m": 905.0}],
            "comparison": [{"event_index": 7, "braking_start_distance_m": 700.4, "minimum_speed_kph": 78.2,
                            "throttle_reapplication_distance_m": None}],
            "matches": [{"match_index": 5, "reference_event_index": 3, "comparison_event_index": 7,
                         "differences": {"braking_start_distance_m": -12.0, "minimum_speed_kph": -3.4,
                                         "throttle_reapplication_distance_m": None},
                         "evidence_labels": ["earlier braking", "full throttle occurred later", "braked over a longer distance"]}]}
        shown = self.regions(self.region(0.2, 650, matched_event_index=5), events=events)[0]
        self.assertEqual(shown["summary"], "Earlier braking, later to full throttle")
        self.assertEqual(shown["facts"], [
            {"name": "Brake at", "reference": "712 m", "comparison": "700 m", "difference": "-12 m"},
            {"name": "Minimum speed", "reference": "82 km/h", "comparison": "78 km/h", "difference": "-3 km/h"},
            # The compared lap never got back to full throttle: a gap, never zero.
            {"name": "Full throttle at", "reference": "905 m", "comparison": None, "difference": None}])

    def test_a_difference_that_rounds_away_is_not_a_negative_zero(self):
        evidence = {"reference_min_speed_kph": 200.0, "comparison_min_speed_kph": 199.6, "minimum_speed_difference_kph": -0.4}
        self.assertEqual(self.regions(self.region(0.2, 650, evidence=evidence))[0]["facts"][0]["difference"], "0 km/h")

    def test_without_an_event_the_averages_are_used_and_absent_ones_left_out(self):
        evidence = {"labels": ["mixed trace difference"], "reference_min_speed_kph": 200.2, "comparison_min_speed_kph": 195.9,
                    "minimum_speed_difference_kph": -4.3, "reference_mean_throttle": 0.914,
                    "comparison_mean_throttle": 0.8, "mean_throttle_difference": -0.114}
        shown = self.regions(self.region(0.2, 650, evidence=evidence))[0]
        self.assertEqual(shown["summary"], "")  # a neutral observation says nothing useful
        self.assertEqual(shown["facts"], [
            {"name": "Minimum speed", "reference": "200 km/h", "comparison": "196 km/h", "difference": "-4 km/h"},
            {"name": "Average throttle", "reference": "91%", "comparison": "80%", "difference": "-11%"}])
        self.assertEqual(self.regions({**self.region(0.2, 650), "evidence": None})[0]["facts"], [])


class MapOrientationTests(unittest.TestCase):
    """Stored map points run (driver's left, forward); the page draws them as seen from above, north up."""

    def test_every_start_direction_keeps_right_on_the_right(self):
        # forward (east, south) -> where 10 m ahead and 10 m to the driver's right must land (right, down).
        for forward, ahead, right in (((0, -1), [0, -10], [10, 0]), ((1, 0), [10, 0], [0, 10]),
                                      ((0, 1), [0, 10], [-10, 0]), ((-1, 0), [-10, 0], [0, -10])):
            with self.subTest(forward=forward):
                self.assertEqual(_from_above((0, 10), forward), ahead)
                self.assertEqual(_from_above((-10, 0), forward), right)

    def test_chart_data_turns_the_line_and_keeps_its_gaps(self):
        lap = {key: [1, 2] for key in ("speed_kph", "throttle", "brake", "steering", "gear")}
        payload = {"traces": {"distance_m": [0, 5], "reference": {"lap_number": 2, **lap},
                              "comparisons": [{"lap_number": 3, "delta_s": [0, 0.1], **lap}]},
                   "motion": {"positions": [{"lap_number": 2, "points": [[-10, 0], None], "break_before": [True, False]}]}}
        report = f'<script id="report-data" type="application/json">{json.dumps(payload)}</script>'.encode()
        self.assertEqual(chart_data(report, 3, None, [0, -1])["line"],
                         {"points": [[10, 0], None], "break_before": [True, False]})
        self.assertIsNone(chart_data(report, 3)["line"])
        self.assertIsNone(chart_data(report, 9))


if __name__ == "__main__":
    unittest.main()
