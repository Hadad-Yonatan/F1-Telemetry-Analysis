"""Plain-language findings for the telemetry workspace, read from indexed analysis results.

Every value shown here is a value the analysis already produced (library index rows,
the verified ``analysis.json`` corner catalog, ``consistency.json``). This module only
selects, orders and formats them; it never derives new analysis quantities. Missing
values stay missing and carry a reason.
"""

from __future__ import annotations

from f1_telemetry.corner_catalog import (
    CornerAssociation, CornerComplex, TrackDefinition, TurnDefinition, format_corner_label,
)

# Reports generated with fragment navigation carry this marker; older reports do not.
REPORT_NAVIGATION_MARKER = b'<meta name="f1-report-navigation" content="fragment-v1">'

CONSISTENCY_MINIMUM_LAPS = 3

EVENT_METRICS = (
    # metric key in driving events / corner summaries, plain label, unit kind
    ("braking_start_distance", "Braking starts at", "distance"),
    ("braking_end_distance", "Braking ends at", "distance"),
    ("braking_distance", "Braking distance", "distance"),
    ("peak_brake", "Peak brake input", "input"),
    ("minimum_speed_distance", "Minimum speed at", "distance"),
    ("minimum_speed_kph", "Minimum speed", "speed"),
    ("throttle_reapplication_distance", "Full throttle again at", "distance"),
    ("coast_distance", "Coasting distance", "distance"),
)


def seconds(value, signed=False):
    if value is None:
        return None
    if not signed:
        return f"{value:.3f} s"
    # Display only: a typographic minus (U+2212) for negative deltas.
    return f"{value:+.3f} s".replace("-", "\u2212")


def metres(value, signed=False):
    if value is None:
        return None
    return f"{value:+.1f} m" if signed else f"{value:.1f} m"


def speed(value, signed=False):
    if value is None:
        return None
    return f"{value:+.1f} km/h" if signed else f"{value:.1f} km/h"


def pedal(value, signed=False):
    """Pedal input as the analysis stores it: 0 (none) to 1 (full)."""
    if value is None:
        return None
    return f"{value:+.3f}" if signed else f"{value:.3f}"


UNIT_FORMATS = {"distance": metres, "speed": speed, "input": pedal, "time": seconds}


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


def _missing(reason):
    return {"value": None, "missing": reason}


def _value(text, reason):
    return {"value": text, "missing": None} if text is not None else _missing(reason)


def _strip(region, track_length_m, largest_loss_s):
    """Where a loss region sits on the lap strip, in percent (display geometry, never a new measurement)."""
    if not track_length_m or not largest_loss_s:
        return None
    start = min(max(region["start_distance_m"] / track_length_m, 0), 1)
    end = min(max(region["end_distance_m"] / track_length_m, start), 1)
    return {"x": round(start * 100, 2), "width": round((end - start) * 100, 2),
            "middle": round((start + end) * 50, 2),
            "height": round(max(region["time_loss_s"] / largest_loss_s, 0) * 100)}


def _region(index, region, track, chart_link, strip=None):
    label = region_label(region, track)
    evidence = region.get("evidence") or {}
    rows = [
        ("Minimum speed", speed(evidence.get("reference_min_speed_kph")),
         speed(evidence.get("comparison_min_speed_kph")), speed(evidence.get("minimum_speed_difference_kph"), True)),
        ("Average throttle input", pedal(evidence.get("reference_mean_throttle")),
         pedal(evidence.get("comparison_mean_throttle")), pedal(evidence.get("mean_throttle_difference"), True)),
        ("Average brake input", pedal(evidence.get("reference_mean_brake")),
         pedal(evidence.get("comparison_mean_brake")), pedal(evidence.get("mean_brake_difference"), True)),
    ]
    return {
        "index": index,
        "label": label,
        # A corner name needs the distance beside it; a metre label already is the distance.
        "named": label != _metre_label(region),
        "sector": region["sector"],
        "range": distance_range(region),
        "loss": seconds(region["time_loss_s"], True),
        "loss_s": region["time_loss_s"],
        "observations": list(evidence.get("labels") or ()),
        "trace_rows": [{"name": name, "reference": ref or "Unavailable", "comparison": comp or "Unavailable",
                        "difference": diff or "Unavailable"} for name, ref, comp, diff in rows],
        "chart_link": chart_link,
        "strip": strip,
    }


def _events(events):
    if events is None:
        return {"available": False,
                "missing": "Driving events are not available because this result has no driving-event data."}
    by_index = {"reference": {event["event_index"]: event for event in events.get("reference", ())},
                "comparison": {event["event_index"]: event for event in events.get("comparison", ())}}
    matches = []
    for match in events.get("matches", ()):
        reference = by_index["reference"].get(match["reference_event_index"], {})
        comparison = by_index["comparison"].get(match["comparison_event_index"], {})
        rows = []
        for metric, name, unit in EVENT_METRICS:
            fmt = UNIT_FORMATS[unit]
            key = metric if metric.endswith("_kph") or unit == "input" else f"{metric}_m"
            rows.append({
                "name": name,
                "reference": _value(fmt(reference.get(key)), _event_missing(metric)),
                "comparison": _value(fmt(comparison.get(key)), _event_missing(metric)),
                "difference": _value(fmt(match["differences"].get(key), True),
                                     "Not available because at least one lap has no value."),
            })
        matches.append({"number": match["match_index"] + 1, "rows": rows,
                        "observations": list(match.get("evidence_labels") or ())})
    return {
        "available": True,
        "reference_count": len(by_index["reference"]),
        "comparison_count": len(by_index["comparison"]),
        "matched_count": len(matches),
        "unmatched_reference": len(events.get("unmatched_reference_event_indices", ())),
        "unmatched_comparison": len(events.get("unmatched_comparison_event_indices", ())),
        "matches": matches,
    }


def _event_missing(metric):
    if metric == "throttle_reapplication_distance":
        return "Not available because no sustained full throttle was found before the event window ended."
    return "Not available because the analysis recorded no value."


def _comparison(comparison, track, chart_link, track_length_m=None, largest_loss_s=None):
    regions = [_region(index, region, track, chart_link(comparison["comparison_lap"], index),
                       _strip(region, track_length_m, largest_loss_s))
               for index, region in enumerate(comparison.get("loss_regions") or ())]
    # Largest loss first; equal losses keep track order (the report's region order).
    ranked = sorted(regions, key=lambda item: (-item["loss_s"], item["index"]))
    return {
        "lap": comparison["comparison_lap"],
        "reference_lap": comparison["reference_lap"],
        "official_delta": seconds(comparison["official_delta_s"], True),
        "regions": ranked,
        "events": _events(comparison.get("driving_events")),
    }


def _reason(reason, eligible):
    if reason == "fewer_than_three_eligible_laps":
        count = "one eligible lap" if eligible == 1 else f"{eligible} eligible laps"
        return (f"it needs at least {CONSISTENCY_MINIMUM_LAPS} eligible laps and this session has {count}.")
    if reason == "no_catalog_track":
        return "this track layout has no corner calibration, so corners are not identified."
    if reason == "requires_one_complete_event_per_eligible_lap":
        return "every eligible lap needs exactly one complete braking event at this corner."
    return f"the analysis reported “{reason}”."


def _distribution(distribution, fmt, count):
    return {"count": count, "median": fmt(distribution["median"]), "mad": fmt(distribution["mad"]),
            "minimum": fmt(distribution["minimum"]), "maximum": fmt(distribution["maximum"])}


def _consistency(document):
    if document is None:
        return {"available": False,
                "missing": "No consistency summary: this result has no consistency data."}
    laps = document.get("laps") or ()
    eligible = len(laps)
    if document.get("status") != "available":
        return {"available": False, "missing": "No consistency summary: " + _reason(document.get("reason"), eligible)}
    sectors = [dict(_distribution(value, seconds, eligible), name=f"Sector {number}")
               for number, value in enumerate(document.get("sector_times_s") or (), 1)]
    corners = None
    corner_missing = None
    if document.get("corner_status") == "available":
        corners = []
        for corner in document.get("corners") or ():
            samples = corner.get("samples") or ()
            complete = sum(1 for sample in samples if sample.get("event_status") == "complete")
            item = {"label": f"T{corner['turn_number']} {corner['display_name']}",
                    "duration": _distribution(corner["duration_s"], seconds, len(samples)),
                    "complete_events": complete, "laps": len(samples), "metrics": [], "missing": None}
            if corner.get("event_status") == "available":
                names = {metric: (name, unit) for metric, name, unit in EVENT_METRICS}
                for summary in corner.get("event_summaries") or ():
                    name, unit = names.get(summary["metric"], (summary["metric"], "distance"))
                    item["metrics"].append(dict(_distribution(summary["distribution"], UNIT_FORMATS[unit],
                                                              len(samples)), name=name))
            else:
                item["missing"] = "Event values not available because " + _reason(corner.get("event_reason"), eligible)
            corners.append(item)
    else:
        corner_missing = "Corner consistency not available because " + _reason(document.get("corner_reason"), eligible)
    return {
        "available": True,
        "lap_count": eligible,
        "laps": ", ".join(str(lap["lap_number"]) for lap in laps),
        "lap_time": _distribution(document["lap_time_s"], seconds, eligible),
        "sectors": sectors,
        "corners": corners,
        "corner_missing": corner_missing,
    }


def findings(comparisons, consistency, selected_track, chart_link, track_length_m=None):
    """Overview, ranked loss regions and deeper evidence for one result.

    ``chart_link(comparison_lap, region_index)`` returns the frame URL that shows a
    region's chart range, or None when the report cannot be driven from outside.
    """
    track = track_definition(selected_track)
    largest = max((region["time_loss_s"] for comparison in comparisons
                   for region in comparison.get("loss_regions") or ()), default=None)
    return {
        "calibrated": track is not None,
        "comparisons": [_comparison(comparison, track, chart_link, track_length_m, largest) for comparison in comparisons],
        "consistency": _consistency(consistency),
    }
