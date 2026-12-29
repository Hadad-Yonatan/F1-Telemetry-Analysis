"""Deterministic, self-contained HTML rendering for analysis results."""

from __future__ import annotations

import base64
import html
import json
from dataclasses import asdict
from importlib import resources
from pathlib import Path

from f1_telemetry.consistency import ConsistencyResult, Distribution
from f1_telemetry.corner_catalog import format_corner_label
from f1_telemetry.lap_analysis import AnalysisResult, LapComparison, ResampledLap
from f1_telemetry.motion_analysis import MotionResult
from f1_telemetry.report import comparison_stem

REPORT_VERSION = 1
_ASSET_DIRECTORY = "html_assets"


def _asset_bytes(name: str) -> bytes:
    return (
        resources.files("f1_telemetry")
        .joinpath(_ASSET_DIRECTORY, name)
        .read_bytes()
    )


def _asset_text(name: str) -> str:
    return _asset_bytes(name).decode("utf-8")


def _rounded(values: tuple[float, ...], digits: int) -> list[float]:
    return [round(value, digits) for value in values]


def _lap_trace(lap: ResampledLap) -> dict[str, object]:
    return {
        "lap_number": lap.lap_number,
        "elapsed_s": _rounded(lap.elapsed_s, 6),
        "speed_kph": _rounded(lap.speed_kph, 6),
        "throttle": _rounded(lap.throttle, 6),
        "brake": _rounded(lap.brake, 6),
        "steering": _rounded(lap.steering, 6),
        "gear": [int(value) for value in lap.gear],
    }


def _comparison_trace(comparison: LapComparison) -> dict[str, object]:
    trace = _lap_trace(comparison.comparison)
    trace["delta_s"] = _rounded(comparison.delta_s, 6)
    return trace


def _region_label(result: AnalysisResult, comparison_index: int, region_index: int) -> str:
    region = result.comparisons[comparison_index].regions[region_index]
    track = result.catalog_selection.track
    if track is not None and region.corner_context is not None:
        return format_corner_label(track, region.corner_context)
    return (
        f"Sector {region.sector}, "
        f"{region.start_distance:.3f}\u2013{region.end_distance:.3f} m"
    )


def _report_payload(
    result: AnalysisResult,
    document: dict[str, object],
) -> dict[str, object]:
    if not result.comparisons:
        raise ValueError("HTML report requires at least one comparison")
    reference = result.comparisons[0].reference
    for comparison in result.comparisons:
        if comparison.reference != reference:
            raise ValueError("HTML report comparisons must share one reference trace")
        if comparison.comparison.distance != reference.distance:
            raise ValueError("HTML report traces must share one distance grid")

    initial = min(
        result.comparisons,
        key=lambda comparison: (
            abs(comparison.official_delta_s),
            comparison.comparison_lap,
        ),
    )
    presentation = {
        "initial_comparison_lap": initial.comparison_lap,
        "session_uid_label": str(result.session.session_uid),
        "comparisons": [
            {
                "comparison_lap": comparison.comparison_lap,
                "artifact_links": {
                    "csv": f"{comparison_stem(comparison)}.csv",
                    "svg": f"{comparison_stem(comparison)}.svg",
                },
                "region_labels": [
                    _region_label(result, comparison_index, region_index)
                    for region_index in range(len(comparison.regions))
                ],
            }
            for comparison_index, comparison in enumerate(result.comparisons)
        ],
    }
    output = {
        "report_version": REPORT_VERSION,
        "analysis": document,
        "presentation": presentation,
        "traces": {
            "distance_m": _rounded(reference.distance, 3),
            "reference": _lap_trace(reference),
            "comparisons": [
                _comparison_trace(comparison) for comparison in result.comparisons
            ],
        },
    }
    if result.motion is not None:
        selected = {comparison.comparison_lap for comparison in result.comparisons}
        output["motion"] = {
            "reference_lap": result.motion.reference_lap,
            "positions": [
                {"lap_number": lap.lap_number, "points": lap.positions_m, "break_before": lap.break_before}
                for lap in result.motion.laps
                if lap.lap_number == result.motion.reference_lap or lap.lap_number in selected
            ],
            "summaries": [asdict(summary) for summary in result.motion.comparisons if summary.lap_number in selected],
        }
    return output


def _safe_json(document: dict[str, object]) -> str:
    serialized = json.dumps(
        document,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return (
        serialized.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _distribution_row(label: str, summary: Distribution) -> str:
    values = "".join(
        f"<td>{value:.3f}</td>"
        for value in (summary.minimum, summary.maximum, summary.median, summary.mad)
    )
    return f'<tr><th scope="row">{html.escape(label)}</th>{values}</tr>'


def _distribution_table(caption: str, rows: str) -> str:
    return (
        '<div class="table-scroll"><table>'
        f"<caption>{html.escape(caption)}</caption>"
        '<thead><tr><th scope="col">Metric</th><th scope="col">Minimum</th>'
        '<th scope="col">Maximum</th><th scope="col">Median</th>'
        f'<th scope="col">MAD</th></tr></thead><tbody>{rows}</tbody></table></div>'
    )


def _consistency_section(result: ConsistencyResult | None) -> str:
    if result is None:
        return ""
    if result.lap_time_s is None or result.trend is None:
        content = "<p>Unavailable: at least three eligible laps are required.</p>"
    else:
        rows = _distribution_row("Lap", result.lap_time_s)
        rows += "".join(
            _distribution_row(f"Sector {index}", summary)
            for index, summary in enumerate(result.sector_times_s, 1)
        )
        content = _distribution_table("Official times (seconds)", rows)
        content += (
            f"<p>Trend: {result.trend.slope_s_per_attempt:+.3f} s per eligible attempt; "
            f"intercept {result.trend.intercept_s:.3f} s.</p>"
        )
        if result.corner_status == "unavailable":
            content += "<p>Corner consistency is unavailable without a matching corner catalog.</p>"
        else:
            for corner in result.corners:
                label = f"T{corner.turn_number} · {corner.display_name}"
                rows = _distribution_row("Duration (s)", corner.duration_s)
                rows += "".join(
                    _distribution_row(item.metric.replace("_", " "), item.distribution)
                    for item in corner.event_summaries
                )
                content += f"<details><summary>{html.escape(label)}</summary>"
                content += _distribution_table(label, rows)
                if corner.event_status == "unavailable":
                    content += "<p>Event summary requires one complete event on every eligible lap.</p>"
                content += "</details>"
    return (
        '<section class="block" aria-labelledby="consistency-heading">'
        '<h2 id="consistency-heading">Lap consistency</h2>'
        f'<p>{len(result.laps)} eligible laps · method {html.escape(result.method_version)}.</p>'
        f"{content}</section>"
    )


def _motion_map(result: MotionResult | None) -> str:
    """The track map beside the cursor values; absent when there is no usable driving line."""
    if result is None or result.transform is None:
        return ""
    return '''
          <figure class="map-figure">
            <svg id="motion-map" tabindex="0" role="img"
                 aria-label="Track map. Use arrow keys to move the synchronized cursor and Escape to reset zoom."
                 viewBox="0 0 1 1"></svg>
            <figcaption id="motion-map-label"></figcaption>
          </figure>'''


def _motion_section(result: MotionResult | None) -> str:
    if result is None:
        return ""
    if result.transform is None:
        map_note = "<p>Track map unavailable: no usable reference timing-line anchor.</p>"
    else:
        map_note = "<p>On the track map, laps are aligned by distance. Gaps show missing samples.</p>"
    note = "" if result.status == "available" else "<p>No shared valid motion samples.</p>"
    return f'''
    <section class="block" aria-labelledby="motion-heading">
      <h2 id="motion-heading">Motion and track map</h2>
      <p>Reference: retained driving line from lap {result.reference_lap}.
        <a href="motion.json">Motion JSON</a> · <a href="track-map.svg">Track map SVG</a>
      </p>
      {map_note}
      {note}
      <details>
        <summary>Shared-sample dynamics</summary>
        <div class="table-scroll"><table>
          <caption>Paired medians on the same valid distances</caption>
          <thead><tr><th scope="col">Metric</th><th scope="col">Samples</th><th scope="col">Reference</th>
            <th scope="col">Comparison</th><th scope="col">Paired difference</th></tr></thead>
          <tbody id="motion-summary"></tbody>
        </table></div>
      </details>
    </section>'''


def render_html_report(
    result: AnalysisResult,
    document: dict[str, object],
) -> str:
    """Render an offline report from a completed result and canonical document."""
    payload = _safe_json(_report_payload(result, document))
    css = _asset_text("report.css")
    javascript = _asset_text("report.js")
    font = base64.b64encode(_asset_bytes("overpass-latin.woff2")).decode("ascii")
    title = (
        html.escape(result.capture.basename, quote=True)
        .replace("\u2028", "&#8232;")
        .replace("\u2029", "&#8233;")
    )
    panels = "\n".join(
        f'''          <section class="chart-panel" data-channel="{channel}">
            <h3>{label}</h3>
            <svg class="telemetry-chart" data-channel="{channel}" role="img" aria-label="{label} telemetry chart" viewBox="0 0 900 150" preserveAspectRatio="none"></svg>
          </section>'''
        for channel, label in (
            ("speed_kph", "Speed"),
            ("delta_s", "Delta"),
            ("throttle", "Throttle"),
            ("brake", "Brake"),
            ("steering", "Steering"),
            ("gear", "Gear"),
        )
    )
    motion_map = _motion_map(result.motion)
    return f'''<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="f1-report-navigation" content="fragment-v1">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; connect-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; font-src data:; img-src data:; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'">
  <title>Telemetry report — {title}</title>
  <style>
@font-face {{font-family:"Overpass";font-style:normal;font-weight:400 800;font-display:block;src:url(data:font/woff2;base64,{font}) format("woff2");unicode-range:U+0-B6,U+B8-10FFFF}}
{css}
  </style>
</head>
<body>
  <a class="skip-link" href="#report-main">Skip to report</a>
  <header class="page-header">
    <h1>Driver analysis</h1>
    <p id="capture-name" class="capture-name"></p>
  </header>

  <main id="report-main" tabindex="-1">
    <section class="comparison-summary" aria-labelledby="comparison-heading">
      <div class="comparison-title">
        <h2 id="comparison-heading"></h2>
        <label class="comparison-picker">Comparison
          <select id="comparison-select" aria-label="Comparison lap"></select>
        </label>
      </div>
      <dl id="delta-summary" class="delta-grid"></dl>
    </section>

    <div class="analysis-layout">
      <section class="charts" aria-labelledby="charts-heading">
        <div class="chart-heading">
          <h2 id="charts-heading" tabindex="-1">Telemetry traces</h2>
          <ul class="line-key" aria-label="Line styles">
            <li class="key-reference">Reference</li><li class="key-comparison">Comparison</li><li class="key-delta">Delta</li>
          </ul>
          <button id="reset-zoom" type="button">Reset view</button>
        </div>
        <div class="readout{" readout--map" if motion_map else ""}">{motion_map}
        <div class="cursor-card" aria-live="polite">
          <p id="cursor-distance" class="cursor-distance"></p>
          <div class="table-scroll">
            <table>
              <thead><tr><th scope="col">Channel</th><th scope="col">Reference</th><th scope="col">Comparison</th></tr></thead>
              <tbody id="cursor-values"></tbody>
            </table>
          </div>
        </div>
        </div>
        <div id="chart-stack" class="chart-stack" tabindex="0" aria-label="Synchronized telemetry charts. Use arrow keys to move the cursor and Escape to reset zoom.">
{panels}
        </div>
        <fieldset class="channel-controls">
          <legend>Visible channels</legend>
          <label><input type="checkbox" value="speed_kph" checked> Speed</label>
          <label><input type="checkbox" value="delta_s" checked> Delta</label>
          <label><input type="checkbox" value="throttle" checked> Throttle</label>
          <label><input type="checkbox" value="brake" checked> Brake</label>
          <label><input type="checkbox" value="steering" checked> Steering</label>
          <label><input type="checkbox" value="gear" checked> Gear</label>
        </fieldset>
      </section>

      <aside class="regions" aria-labelledby="regions-heading">
        <h2 id="regions-heading">Loss regions</h2>
        <div id="regions" class="region-list"></div>
      </aside>
    </div>

    {_consistency_section(result.consistency)}

    {_motion_section(result.motion)}

    <section class="block" aria-labelledby="session-heading">
      <h2 id="session-heading">Capture and processing</h2>
      <dl id="session-summary" class="summary-grid"></dl>
      <div class="table-scroll">
        <table>
          <caption>Lap eligibility</caption>
          <thead><tr><th scope="col">Lap</th><th scope="col">Official</th><th scope="col">S1</th><th scope="col">S2</th><th scope="col">S3</th><th scope="col">Status</th></tr></thead>
          <tbody id="eligibility-body"></tbody>
        </table>
      </div>
    </section>

    <nav class="block" aria-labelledby="files-heading">
      <h2 id="files-heading">Files</h2>
      <p class="file-links"><a href="analysis.json">Analysis JSON</a> <a href="report.md">Markdown report</a>
        <a id="csv-link" href="">Selected CSV</a> <a id="svg-link" href="">Selected SVG</a></p>
    </nav>
  </main>
  <footer>Report format 1 · Analysis schema {result.config.schema_version} · Algorithm {html.escape(result.config.algorithm_version)}</footer>
  <script id="report-data" type="application/json">{payload}</script>
  <script>{javascript}</script>
</body>
</html>
'''


def write_html_report(
    result: AnalysisResult,
    document: dict[str, object],
    output: Path,
) -> None:
    """Write a deterministic HTML report without overwriting."""
    with output.open("x", encoding="utf-8", newline="\n") as file:
        file.write(render_html_report(result, document))
