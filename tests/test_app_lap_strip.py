"""Lap strip geometry and humanised detail values: display only, never invented."""

import unittest
from importlib.util import find_spec
from types import SimpleNamespace

from f1_telemetry.app_workspace import findings


def region(start, end, loss):
    return {"sector": 1, "start_distance_m": start, "end_distance_m": end, "time_loss_s": loss}


def comparison(lap, *regions):
    return {"comparison_lap": lap, "reference_lap": 9, "official_delta_s": 0.5, "loss_regions": list(regions)}


def strips(comparisons, length):
    shown = findings(comparisons, None, None, lambda lap, index: None, length)
    return {item["lap"]: [entry["strip"] for entry in item["regions"]] for item in shown["comparisons"]}


class LapStripTests(unittest.TestCase):
    def test_position_and_height_are_the_stored_distance_and_loss(self):
        shown = strips([comparison(1, region(250, 500, 0.2), region(500, 1000, 0.4)), comparison(2, region(0, 100, 0.1))], 1000)
        # Ranked like the list (largest first); one height scale across every compared lap.
        self.assertEqual(shown[1], [{"x": 50.0, "width": 50.0, "middle": 75.0, "height": 100},
                                    {"x": 25.0, "width": 25.0, "middle": 37.5, "height": 50}])
        self.assertEqual(shown[2], [{"x": 0.0, "width": 10.0, "middle": 5.0, "height": 25}])

    def test_no_strip_without_a_known_track_length(self):
        for length in (None, 0):
            self.assertEqual(strips([comparison(1, region(0, 10, 0.1))], length), {1: [None]})

    def test_a_region_past_the_nominal_length_stays_on_the_strip(self):
        (strip,), = strips([comparison(1, region(990, 1010, 0.1))], 1000).values()
        self.assertEqual((strip["x"], strip["width"]), (99.0, 1.0))


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class DetailFactTests(unittest.TestCase):
    def test_a_missing_time_is_never_shown_as_zero(self):
        from f1_telemetry.library_web import _lap_facts, format_lap_time
        self.assertEqual(format_lap_time(87338), "1:27.338")
        for missing in (None, 0):
            self.assertEqual(format_lap_time(missing), "No time")
        lap = SimpleNamespace(official_lap_time_ms=0, eligible=False, setup_fingerprint=None,
                              details={"sector_times_ms": [17613, 0, 0], "reason": "incomplete"})
        facts = dict(_lap_facts(lap))
        self.assertEqual((facts["Official time"], facts["Sector 1"], facts["Sector 2"]), ("No time", "0:17.613", "No time"))
        self.assertIsNone(facts["Marked valid by the game"], "unknown stays unknown")


if __name__ == "__main__":
    unittest.main()
