"""Local read-only Flask adapter for the telemetry library."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
from contextlib import closing
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path

from flask import Flask, Response, abort, jsonify, render_template, request, url_for
from werkzeug.exceptions import HTTPException

from f1_telemetry.library import LibraryError, open_database
from f1_telemetry.library_service import ArtifactEntry, LibraryService, PageRequest, SessionFilters


_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
_LOOPBACK_HOST = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::([1-9][0-9]{0,4}))?", re.IGNORECASE)
_DIGEST = re.compile(r"[0-9a-f]{64}")
_BASENAME = re.compile(r"[a-z0-9][a-z0-9_.-]*")
_QUERY_KEYS = {
    "track_id", "created_from", "created_through", "mode", "team_id",
    "setup_fingerprint", "algorithm_version", "consistency", "corner_consistency", "page", "page_size",
}
_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".json": "application/json",
    ".csv": "text/csv; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml",
}
_PAGE_CSP = "default-src 'none'; style-src 'self'; font-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
_ARTIFACT_CSP = (
    "sandbox allow-scripts allow-downloads; default-src 'none'; connect-src 'none'; "
    "script-src 'unsafe-inline'; style-src 'unsafe-inline'; font-src data:; img-src data:; "
    "object-src 'none'; frame-ancestors 'self'; form-action 'none'; base-uri 'none'"
)


def _int(value: str | None, field: str) -> int | None:
    if value is None:
        return None
    if len(value) > 20 or re.fullmatch(r"-?[0-9]+", value) is None:
        raise ValueError(f"{field} must be an integer")
    return int(value)


def _date(value: str | None, field: str) -> date | None:
    if value is None:
        return None
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        raise ValueError(f"{field} must be a YYYY-MM-DD date")
    return date.fromisoformat(value)


def _filters() -> tuple[SessionFilters, PageRequest, dict[str, str]]:
    args = request.args
    if set(args) - _QUERY_KEYS or any(len(args.getlist(key)) != 1 for key in args):
        abort(400, description="Unknown or repeated query parameter.")
    values = {key: value for key, value in args.items() if value}
    try:
        page = _int(values.get("page"), "page")
        page_size = _int(values.get("page_size"), "page_size")
        return (
            SessionFilters(
                track_id=_int(values.get("track_id"), "track_id"),
                created_from=_date(values.get("created_from"), "created_from"),
                created_through=_date(values.get("created_through"), "created_through"),
                mode=values.get("mode"),
                team_id=_int(values.get("team_id"), "team_id"),
                setup_fingerprint=values.get("setup_fingerprint"),
                algorithm_version=values.get("algorithm_version"),
                consistency=values.get("consistency"),
                corner_consistency=values.get("corner_consistency"),
            ),
            PageRequest(page if page is not None else 1, page_size if page_size is not None else 25),
            values,
        )
    except ValueError as error:
        abort(400, description=str(error))


def _id(value: str) -> str:
    if _DIGEST.fullmatch(value) is None:
        abort(400, description="Expected a lowercase SHA-256 identifier.")
    return value


def _summary(summary) -> dict:
    value = asdict(summary)
    value["mode"] = summary.mode
    value["capture_created_unix_ns"] = str(summary.capture_created_unix_ns)
    return value


def _capture_date(nanoseconds: int) -> str:
    return (date(1970, 1, 1) + timedelta(days=nanoseconds // 86_400_000_000_000)).isoformat()


def _artifact_bytes(entry: ArtifactEntry, name: str) -> bytes:
    root, artifact = entry.bundle_root, entry.artifact
    if artifact.path != name or not _BASENAME.fullmatch(name) or not root.is_absolute():
        abort(404)
    try:
        if root.is_symlink() or root.resolve(strict=True) != root:
            abort(404)
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    abort(404)
                if info.st_size != artifact.size_bytes:
                    abort(409, description="This artifact changed since import. Verify or rebuild the index.")
                raw = stream.read(artifact.size_bytes + 1)
        finally:
            os.close(directory)
    except OSError:
        abort(404)
    if len(raw) != artifact.size_bytes or hashlib.sha256(raw).hexdigest() != artifact.sha256:
        abort(409, description="This artifact changed since import. Verify or rebuild the index.")
    return raw


def format_lap_time(milliseconds) -> str:
    # An unfinished lap is stored with a zero time: that is a missing time, not 0:00.000.
    if not milliseconds:
        return "No time"
    minutes, remainder = divmod(int(milliseconds), 60_000)
    return f"{minutes}:{remainder / 1000:06.3f}"


# Detail pages: stored values in words and units. The full record stays available behind "Stored values".
def _measure(value, digits, unit=""):
    return None if value is None else f"{value:.{digits}f}{unit}"


def _yes(value):
    return None if value is None else "Yes" if value else "No"


def _lap_facts(lap):
    details = lap.details
    sectors = details.get("sector_times_ms") or ()
    return [
        ("Official time", format_lap_time(lap.official_lap_time_ms)),
        *((f"Sector {number}", format_lap_time(value)) for number, value in enumerate(sectors, 1)),
        ("Used for comparison", _yes(lap.eligible)),
        ("Status", str(details.get("reason") or "Unavailable").capitalize()),
        ("Marked valid by the game", _yes(details.get("officially_valid"))),
        ("Complete lap", _yes(details.get("structurally_complete"))),
        ("Setup", f"Setup {lap.setup_fingerprint[:12]}" if lap.setup_fingerprint else None),
    ]


def _region_facts(region):
    evidence = region.get("evidence") or {}
    facts = [
        ("Lap distance", f"{region['start_distance_m']:.0f}–{region['end_distance_m']:.0f} m"),
        ("Sector", region["sector"]),
        ("Time lost", f"{region['time_loss_s']:+.3f} s"),
    ]
    for key, label, digits, unit in (("min_speed_kph", "minimum speed", 1, " km/h"),
                                     ("mean_throttle", "average throttle (0 to 1)", 3, ""),
                                     ("mean_brake", "average brake (0 to 1)", 3, "")):
        facts += [(f"{role} {label}", _measure(evidence.get(f"{role.lower()}_{key}"), digits, unit))
                  for role in ("Reference", "Comparison")]
    labels = evidence.get("labels") or ()
    return facts + [("Observed in the telemetry", "; ".join(labels).capitalize() if labels else "Nothing further")]


def _corner_facts(corner):
    return [("Name", corner["display_name"]), ("Direction", str(corner["direction"]).capitalize()),
            ("Entry", _measure(corner["entry_distance_m"], 0, " m")),
            ("Apex", _measure(corner["apex_distance_m"], 0, " m")),
            ("Exit", _measure(corner["exit_distance_m"], 0, " m"))]


def _setup_facts(setup):
    return [(key.replace("_", " ").capitalize(), f"{value:.6g}" if isinstance(value, float) else value)
            for key, value in setup.items()]


def create_app(database: str | Path, *, sessions_path: str = "/") -> Flask:
    service = LibraryService(Path(database).absolute())
    app = Flask(__name__, template_folder="library_templates", static_folder="library_assets")
    app.jinja_env.filters["capture_date"] = _capture_date
    app.jinja_env.filters["lap_time"] = format_lap_time
    app.jinja_env.globals["database_path"] = str(service.database)

    def api(data, **extra):
        return jsonify(schema_version=1, data=data, **extra)

    def back_to(session):
        return url_for("session_page", bundle_id=session.summary.bundle_id), "Back to session"

    def session_or_404(bundle_id: str):
        session = service.get_session(_id(bundle_id))
        if session is None:
            abort(404, description="Session not found.")
        return session

    @app.before_request
    def require_loopback_host():
        # Werkzeug's trusted-list matching splits IPv6 entries at the first colon.
        match = _LOOPBACK_HOST.fullmatch(request.headers.get("Host", ""))
        if match is None or (match[1] is not None and int(match[1]) > 65535):
            if request.path.startswith("/api/v1/"):
                return jsonify(schema_version=1, error={"status": 400, "message": "Untrusted Host."}), 400
            return Response("Untrusted Host.\n", status=400, content_type="text/plain; charset=utf-8")

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("Content-Security-Policy", _PAGE_CSP)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(HTTPException)
    def http_error(error):
        if request.path.startswith("/api/v1/"):
            return jsonify(schema_version=1, error={"status": error.code, "message": error.description}), error.code
        return render_template("error.html", error=error), error.code

    @app.errorhandler(sqlite3.Error)
    @app.errorhandler(LibraryError)
    def index_error(error):
        app.logger.warning("Library query failed: %s", error)
        if request.path.startswith("/api/v1/"):
            return jsonify(schema_version=1, error={"status": 503, "message": "Library index unavailable."}), 503
        return render_template("error.html", error={"code": 503, "description": "Library index unavailable. Initialize or verify the index."}), 503

    @app.get(sessions_path)
    def sessions():
        filters, page, values = _filters()
        result = service.list_sessions(filters, page)
        query = {key: value for key, value in values.items() if key != "page"}
        return render_template(
            "sessions.html", result=result, query=query,
            previous=url_for("sessions", page=result.page - 1, **query) if result.page > 1 else None,
            following=url_for("sessions", page=result.page + 1, **query)
            if result.page * result.page_size < result.total else None,
        )

    @app.get("/sessions/<bundle_id>")
    def session_page(bundle_id):
        session = session_or_404(bundle_id)
        return render_template(
            "session.html", session=session, laps=service.list_laps(bundle_id),
            comparisons=service.list_comparisons(bundle_id), corners=service.list_corners(bundle_id),
            artifacts=service.list_artifacts(bundle_id), consistency=service.get_consistency(bundle_id),
            motion=service.get_motion(bundle_id),
        )

    @app.get("/api/v1/sessions/<bundle_id>/laps/<int:number>")
    @app.get("/sessions/<bundle_id>/laps/<int:number>")
    def lap_detail(bundle_id, number):
        session = session_or_404(bundle_id)
        if not 1 <= number <= 100:
            abort(404)
        lap = service.get_lap(bundle_id, number)
        if lap is None:
            abort(404)
        if request.path.startswith("/api/"):
            return api(asdict(lap))
        return render_template(
            "detail.html", title=f"Lap {number}", data=asdict(lap), facts=_lap_facts(lap), back=back_to(session),
            link=(url_for("setup_detail", fingerprint=lap.setup_fingerprint), "View setup") if lap.setup_fingerprint else None)

    @app.get("/api/v1/sessions/<bundle_id>/comparisons/<int:number>")
    @app.get("/sessions/<bundle_id>/comparisons/<int:number>")
    def comparison_detail(bundle_id, number):
        session = session_or_404(bundle_id)
        if not 1 <= number <= 100:
            abort(404)
        comparison = service.get_comparison(bundle_id, number)
        if comparison is None:
            abort(404)
        if request.path.startswith("/api/"):
            return api(comparison)
        return render_template("comparison.html", session=session.summary, comparison=comparison)

    @app.get("/api/v1/sessions/<bundle_id>/comparisons/<int:number>/regions/<int:index>")
    @app.get("/sessions/<bundle_id>/comparisons/<int:number>/regions/<int:index>")
    def region_detail(bundle_id, number, index):
        session = session_or_404(bundle_id)
        if not 1 <= number <= 100:
            abort(404)
        regions = service.list_regions(bundle_id, number)
        if index >= len(regions):
            abort(404)
        if request.path.startswith("/api/"):
            return api(regions[index])
        return render_template(
            "detail.html", title=f"Loss region {index + 1}", data=regions[index], facts=_region_facts(regions[index]),
            back=(url_for("comparison_detail", bundle_id=bundle_id, number=number), f"Back to lap {number} comparison"))

    @app.get("/api/v1/sessions/<bundle_id>/corners/<turn_id>")
    @app.get("/sessions/<bundle_id>/corners/<turn_id>")
    def corner_detail(bundle_id, turn_id):
        session = session_or_404(bundle_id)
        corner = next((item for item in service.list_corners(bundle_id) if item["turn_id"] == turn_id), None)
        if corner is None:
            abort(404)
        if request.path.startswith("/api/"):
            return api(corner)
        return render_template("detail.html", title=f"Turn {corner['number']}", data=corner,
                               facts=_corner_facts(corner), back=back_to(session))

    @app.get("/api/v1/setups/<fingerprint>")
    @app.get("/setups/<fingerprint>")
    def setup_detail(fingerprint):
        setup = service.get_setup(_id(fingerprint))
        if setup is None:
            abort(404)
        if request.path.startswith("/api/"):
            return api({"fingerprint": fingerprint, "values": setup})
        return render_template("detail.html", title="Setup details", data=setup, facts=_setup_facts(setup),
                               fingerprint=fingerprint)

    @app.get("/api/v1/bundles")
    @app.get("/api/v1/sessions")
    def api_sessions():
        filters, page, _ = _filters()
        result = service.list_sessions(filters, page)
        return api(
            [_summary(row) for row in result.items],
            pagination={"page": result.page, "page_size": result.page_size, "total": result.total},
        )

    @app.get("/api/v1/bundles/<bundle_id>")
    @app.get("/api/v1/sessions/<bundle_id>")
    def api_session(bundle_id):
        session = session_or_404(bundle_id)
        return api({
            **_summary(session.summary), "capture_sha256": session.capture_sha256,
            "capture_size_bytes": session.capture_size_bytes, "context": session.context,
        })

    @app.get("/api/v1/sessions/<bundle_id>/consistency")
    def api_consistency(bundle_id):
        session_or_404(bundle_id)
        consistency = service.get_consistency(bundle_id)
        if consistency is None:
            abort(404, description="No indexed consistency result for this bundle.")
        return api(consistency)

    @app.get("/api/v1/sessions/<bundle_id>/motion")
    def api_motion(bundle_id):
        session_or_404(bundle_id)
        motion = service.get_motion(bundle_id)
        if motion is None:
            abort(404, description="No indexed motion result for this bundle.")
        return api(motion)

    @app.get("/api/v1/experiments")
    @app.get("/experiments")
    def experiments():
        rows = service.list_experiments()
        if request.path.startswith("/api/"):
            return api(rows)
        return render_template("experiments.html", rows=rows)

    @app.get("/api/v1/experiments/<experiment_id>")
    @app.get("/experiments/<experiment_id>")
    def experiment_detail(experiment_id):
        result = service.get_experiment(_id(experiment_id))
        if result is None:
            abort(404, description="Experiment not found.")
        if request.path.startswith("/api/"):
            return api(result)
        return render_template("experiment.html", experiment=result)

    @app.get("/api/v1/sessions/<bundle_id>/<collection>")
    def api_collection(bundle_id, collection):
        session = session_or_404(bundle_id)
        if collection == "laps":
            return api([asdict(lap) for lap in service.list_laps(bundle_id)])
        if collection == "comparisons":
            return api(service.list_comparisons(bundle_id))
        if collection == "corners":
            return api(service.list_corners(bundle_id))
        if collection == "artifacts":
            return api([
                {**asdict(item), "url": (
                    url_for("artifact", bundle_id=bundle_id, name=item.path)
                    if session.summary.manifested else None
                )}
                for item in service.list_artifacts(bundle_id)
            ])
        abort(404)

    @app.get("/api/v1/sessions/<bundle_id>/comparisons/<int:number>/regions")
    def api_regions(bundle_id, number):
        session_or_404(bundle_id)
        if not 1 <= number <= 100 or service.get_comparison(bundle_id, number) is None:
            abort(404)
        return api(service.list_regions(bundle_id, number))

    @app.get("/reports/<bundle_id>")
    def report_page(bundle_id):
        bundle_id = _id(bundle_id)
        if service.get_artifact(bundle_id, "report.html", manifested_only=True) is None:
            abort(404)
        response = app.make_response(render_template("report_frame.html", bundle_id=bundle_id,
                                                     source_name=session_or_404(bundle_id).summary.capture_basename))
        response.headers["Content-Security-Policy"] = _PAGE_CSP + "; frame-src 'self'"
        return response

    @app.get("/artifacts/<bundle_id>/<name>")
    def artifact(bundle_id, name):
        mime_type = _MIME_TYPES.get(Path(name).suffix)
        if mime_type is None or _BASENAME.fullmatch(name) is None:
            abort(404)
        entry = service.get_artifact(_id(bundle_id), name, manifested_only=True)
        if entry is None:
            abort(404)
        response = Response(_artifact_bytes(entry, name), content_type=mime_type)
        response.headers["Content-Security-Policy"] = _ARTIFACT_CSP
        # Executable artifacts are downloads except for viewing the verified report (?embed=1):
        # in the frame, opened in its own tab or typed in. The artifact CSP sandbox keeps it in an
        # opaque origin either way. Fetch metadata, when sent, must be this origin (or the user).
        inline_report = (
            name == "report.html" and request.args.get("embed") == "1"
            and request.headers.get("Sec-Fetch-Dest", "document") in ("iframe", "document")
            and request.headers.get("Sec-Fetch-Site", "none") in ("same-origin", "none")
        )
        if name.endswith((".html", ".svg")) and not inline_report:
            response.headers["Content-Disposition"] = f'attachment; filename="{name}"'
        return response

    return app


def serve(database: Path, host: str, port: int) -> None:
    if host not in _LOOPBACK:
        raise LibraryError("host must be localhost, 127.0.0.1, or ::1")
    if not 1 <= port <= 65535:
        raise LibraryError("port must be between 1 and 65535")
    with closing(open_database(database)):
        pass
    print(f"Telemetry library: {database.absolute()}", flush=True)
    bind_host = "127.0.0.1" if host == "localhost" else host
    create_app(database).run(host=bind_host, port=port, debug=False, use_reloader=False)
