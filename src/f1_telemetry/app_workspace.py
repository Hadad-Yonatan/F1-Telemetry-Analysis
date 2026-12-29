"""Where a lap lost time, and its chart data, read from saved analysis results.

Every value shown here is a value the analysis already produced (library index rows,
the verified ``analysis.json`` corner catalog, the traces inside the verified report). This module only
selects, orders and formats them; it never derives new analysis quantities. Missing
values stay missing and carry a reason.
"""

from __future__ import annotations

import json

from f1_telemetry.corner_catalog import (
    CornerAssociation, CornerComplex, TrackDefinition, TurnDefinition, format_corner_label,
)

REPORT_DATA_START = b'<script id="report-data" type="application/json">'
REPORT_DATA_END = b"</script>"
TRACE_CHANNELS = ("lap_number", "speed_kph", "throttle", "brake", "steering", "gear")


def _from_above(point, forward):
    """A stored map point in the game's own axes (east right, south down), so circuits look as on a map."""
    (x, y), (east, south) = point, forward
    return [x * south + y * east, y * south - x * east]


def chart_data(report, lap, selected_track=None, forward=None):
    """The stored traces of one compared lap and its reference, or None if the report holds none.

    ``report`` is the verified ``report.html``: every report version embeds its traces as JSON (with
    ``<`` escaped), so results saved by any version draw the same charts. Values are passed on unchanged.
    """
    start = report.find(REPORT_DATA_START)
    end = report.find(REPORT_DATA_END, start)
    if start < 0 or end < 0:
        return None
    try:
        payload = json.loads(report[start + len(REPORT_DATA_START):end])
        traces = payload["traces"]
        comparison = next((item for item in traces["comparisons"] if item["lap_number"] == lap), None)
        if comparison is None:
            return None
        data = {
            "distance_m": traces["distance_m"],
            "reference": {key: traces["reference"][key] for key in TRACE_CHANNELS},
            "comparison": {key: comparison[key] for key in (*TRACE_CHANNELS, "delta_s")},
        }
        lines = {item["lap_number"]: item for item in (payload.get("motion") or {}).get("positions", ())}
        line = lines.get(data["reference"]["lap_number"])
        data["line"] = None if line is None or forward is None else {
            "points": [None if point is None else _from_above(point, forward) for point in line["points"]],
            "break_before": line["break_before"]}
    except (KeyError, TypeError, ValueError):
        return None
    data["turns"] = [{"number": turn["number"], "apex_m": turn["apex_distance_m"]}
                     for turn in (selected_track or {}).get("turns", ())]
    return data


def seconds(value, signed=False):
    if value is None:
        return None
    if not signed:
        return f"{value:.3f} s"
    # Display only: a typographic minus (U+2212) for negative deltas.
    return f"{value:+.3f} s".replace("-", "\u2212")


def _whole(value, unit):
    """A signed whole number; a difference that rounds away reads 0, not -0."""
    return f"{round(value):+d}{unit}" if round(value) else f"0{unit}"


def metres(value, signed=False):
    if value is None:
        return None
    return _whole(value, " m") if signed else f"{value:.0f} m"


def speed(value, signed=False):
    if value is None:
        return None
    return _whole(value, " km/h") if signed else f"{value:.0f} km/h"


def pedal(value, signed=False):
    """Pedal input, stored as 0 (none) to 1 (full), as a percentage."""
    if value is None:
        return None
    return _whole(value * 100, "%") if signed else f"{value * 100:.0f}%"


def track_definition(selected_track):
    """The bundle's selected corner-catalog layout, or None for an uncalibrated layout."""
    if not selected_track:
        return None
    try:
        return TrackDefinition(
            selected_track["track_id"], selected_track["display_name"], selected_track["track_length_m"],
            tuple(TurnDefinition(turn["turn_id"], turn["number"], turn["display_name"], turn["direction"],
                                 turn["entry_distance_m"], turn["apex_distance_m"], turn["exit_distance_m"])
                  for turn in selected_track["turns"]),
            tuple(CornerComplex(item["complex_id"], item["display_name"], tuple(item["turn_ids"]))
                  for item in selected_track["complexes"]),
        )
    except (KeyError, TypeError):
        return None


def region_label(region, track):
    """The report's own label: the corner name on a calibrated layout, otherwise metres only."""
    context = region.get("corner_context")
    if track is not None and context is not None:
        try:
            return format_corner_label(track, CornerAssociation(
                context["primary_turn_id"], tuple(context["overlapping_turn_ids"]), tuple(context["complex_ids"])))
        except (KeyError, TypeError):
            pass
    return _metre_label(region)


def distance_range(region):
    """A loss region's lap-distance range in whole metres (display only; the bundle keeps its values)."""
    return f"{region['start_distance_m']:.0f}–{region['end_distance_m']:.0f} m"


def _metre_label(region):
    return f"Sector {region['sector']}, {distance_range(region)}"


# What a driver can act on, in the order it happens; every other value stays in "All lap data".
EVENT_FACTS = (("Brake at", "braking_start_distance_m", metres), ("Minimum speed", "minimum_speed_kph", speed),
               ("Full throttle at", "throttle_reapplication_distance_m", metres))
AVERAGE_FACTS = (
    ("Minimum speed", "reference_min_speed_kph", "comparison_min_speed_kph", "minimum_speed_difference_kph", speed),
    ("Average throttle", "reference_mean_throttle", "comparison_mean_throttle", "mean_throttle_difference", pedal),
    ("Average brake", "reference_mean_brake", "comparison_mean_brake", "mean_brake_difference", pedal),
)
NEUTRAL_OBSERVATIONS = {"event differences below thresholds", "mixed trace difference"}
# The analysis's own observations, said the way a driver would.
OBSERVATION_WORDS = {
    "full throttle occurred later": "later to full throttle", "full throttle occurred earlier": "earlier to full throttle",
    "braked over a longer distance": "longer braking", "braked over a shorter distance": "shorter braking",
    "lower average throttle": "less throttle", "higher average brake": "more brake",
}


def _summary(*observations):
    """At most two observations as one line, from the first source that says anything."""
    for labels in observations:
        useful = [OBSERVATION_WORDS.get(text, text) for text in labels or () if text not in NEUTRAL_OBSERVATIONS]
        if useful:
            line = ", ".join(useful[:2])
            return line[:1].upper() + line[1:]
    return ""


def _facts(region, events):
    """At most three figures: the matched braking event's, else the stretch's averages. Gaps stay None."""
    match = next((item for item in (events or {}).get("matches", ())
                  if item["match_index"] == region.get("matched_event_index")), None)
    if match is not None:
        reference, comparison = (
            next((event for event in events.get(side, ()) if event["event_index"] == match[f"{side}_event_index"]), {})
            for side in ("reference", "comparison"))
        rows = [(name, fmt(reference.get(key)), fmt(comparison.get(key)), fmt(match["differences"].get(key), True))
                for name, key, fmt in EVENT_FACTS]
    else:
        evidence = region.get("evidence") or {}
        rows = [(name, fmt(evidence.get(ref)), fmt(evidence.get(comp)), fmt(evidence.get(diff), True))
                for name, ref, comp, diff, fmt in AVERAGE_FACTS]
    facts = [dict(zip(("name", "reference", "comparison", "difference"), row)) for row in rows if row[1] or row[2]]
    return match, facts


def _comparison(comparison, track):
    stored = comparison.get("loss_regions") or ()
    labels = [region_label(region, track) for region in stored]
    regions = []
    for index, (region, label) in enumerate(zip(stored, labels)):
        match, facts = _facts(region, comparison.get("driving_events"))
        regions.append({
            "index": index,
            "start_m": region["start_distance_m"],
            "end_m": region["end_distance_m"],
            "label": label,
            # A corner name can need the distance beside it; a metre label already is the distance.
            "named": label != _metre_label(region),
            # Two losses at one corner are told apart by where they are.
            "repeated": labels.count(label) > 1,
            "range": distance_range(region),
            "loss": seconds(region["time_loss_s"], True),
            "loss_s": region["time_loss_s"],
            "summary": _summary((match or {}).get("evidence_labels"), (region.get("evidence") or {}).get("labels")),
            "facts": facts,
        })
    # Largest loss first; equal losses keep track order (the report's region order).
    return {"lap": comparison["comparison_lap"],
            "regions": sorted(regions, key=lambda item: (-item["loss_s"], item["index"]))}


def findings(comparisons, selected_track):
    """Ranked time losses for each compared lap of one result."""
    track = track_definition(selected_track)
    return {"calibrated": track is not None, "comparisons": [_comparison(item, track) for item in comparisons]}
