"""Loopback-only browser controls around the quiet recording service."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import signal
import sqlite3
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Sequence

from flask import abort, jsonify, render_template, request, url_for
from werkzeug.exceptions import HTTPException
from werkzeug.serving import make_server

from f1_telemetry.app_analysis import CaptureAnalysis, format_lap_time
from f1_telemetry.app_inventory import CaptureInventory
from f1_telemetry.app_runtime import ID, AppError, RecordingRuntime, TERMINAL, safe_path
from f1_telemetry.app_settings import register_settings
from f1_telemetry.app_workspace import REPORT_NAVIGATION_MARKER, seconds
from f1_telemetry.app_workspace import findings as workspace_findings
from f1_telemetry.library import init_library
from f1_telemetry.library_service import LibraryService
from f1_telemetry.library_web import create_app as create_library_app
from f1_telemetry.library_web import _DIGEST, _artifact_bytes


# The launcher recognises this app on a port by this name plus the per-run instance
# identifier it finds in the data folder's server file (see docs/launcher-v1.md).
APP_NAME = "f1-telemetry-app"
SERVER_FILE = "server.json"

APP_CSP = (
    "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; "
    "font-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)


STATE_LABELS = {
    "waiting": "Waiting for telemetry", "connected": "Connection verified; preparing recording",
    "recording": "Recording", "stopping": "Stopping safely", "saved": "Recording saved",
    "completed": "Last connection check passed", "cancelled": "Cancelled",
    "timed_out": "Connection timed out", "buffer_full": "Connection buffer full",
    "error": "Operation failed", "interrupted": "Previous operation interrupted",
    "analysing": "Analysing", "finishing": "Finishing", "ready": "Analysis ready",
    "no_laps": "No comparable laps", "failed": "Analysis failed", "recovering": "Recovering",
}

INVENTORY_STATES = (
    ("unverified", "Unverified"), ("verifying", "Verifying"), ("verified", "Verified"),
    ("invalid", "Invalid"), ("interrupted", "Interrupted"), ("recording", "Recording"),
    ("unanalysed", "Unanalysed"), ("analysing", "Analysing"), ("ready", "Analysis ready"),
    ("no_laps", "No comparable laps"), ("failed", "Analysis failed"),
    ("unsupported", "Not analysable"),
)


def format_duration(seconds) -> str:
    """Elapsed seconds as m:ss or h:mm:ss, matching the browser formatter."""
    total = max(0, int(seconds or 0))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def format_clock(unix_seconds) -> str:
    """Local wall-clock time of an operation start, e.g. 19:42."""
    if unix_seconds is None:
        return ""
    return datetime.fromtimestamp(float(unix_seconds)).strftime("%H:%M")


def create_app(runtime: RecordingRuntime):
    """The caller owns runtime.close(); request teardown never stops recording."""
    safe_path(runtime.library_database)
    init_library(runtime.library_database)
    app = create_library_app(runtime.library_database, sessions_path="/sessions")
    app.config["MAX_CONTENT_LENGTH"] = 1024
    app.extensions["recording_runtime"] = runtime
    inventory = CaptureInventory(runtime)
    analysis = CaptureAnalysis(runtime, inventory)
    token = secrets.token_urlsafe(32)
    instance = secrets.token_hex(16)
    app.extensions["app_instance"] = {"instance": instance, "csrf_token": token}

    def response(data, status=200):
        return jsonify(schema_version=1, data=data), status

    def failure(message, status):
        return jsonify(schema_version=1, error={"status": status, "message": message}), status

    @app.before_request
    def require_browser_authority():
        if request.path.startswith("/api/app/v1/") and request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.headers.get("Origin") != request.host_url.rstrip("/"):
                return failure("This action must come from this local app.", 403)
            supplied = request.headers.get("X-CSRF-Token", "")
            if not secrets.compare_digest(supplied.encode("utf-8"), token.encode("ascii")):
                return failure("Refresh the app before trying this action again.", 403)

    @app.after_request
    def recording_headers(result):
        # Full-app pages run only same-origin scripts so recording status follows
        # every screen. Views that set their own policy (verified artifacts) keep
        # it; the report frame page additionally permits only same-origin frames.
        if request.path.startswith("/api/v1/"):
            return result
        if "Content-Security-Policy" not in result.headers:
            result.headers["Content-Security-Policy"] = APP_CSP
        elif request.path.startswith("/reports/"):
            result.headers["Content-Security-Policy"] = APP_CSP + "; frame-src 'self'"
        return result

    @app.context_processor
    def shell_context():
        # A server-rendered snapshot keeps first paint truthful; status.js then polls.
        try:
            job, available = runtime.status(), True
        except (AppError, sqlite3.Error, OSError):
            job, available = None, False
        return {"app_shell": True, "app_status": job, "app_status_available": available,
                "udp_port": runtime.udp_port, "state_labels": STATE_LABELS,
                "terminal_states": TERMINAL, "inventory_states": INVENTORY_STATES,
                # Only pages that host mutations (Record, Sessions) receive the token.
                "csrf_token": token if request.endpoint in ("recording_page", "sessions") else None}

    app.jinja_env.filters["duration"] = format_duration
    app.jinja_env.filters["clock"] = format_clock

    @app.errorhandler(HTTPException)
    def http_error(error):
        if request.path.startswith(("/api/app/v1/", "/api/v1/")):
            return failure(error.description, error.code)
        return render_template("error.html", error=error), error.code

    def run(action):
        try:
            return action()
        except AppError as error:
            return failure(str(error), error.status)
        except (sqlite3.Error, OSError):
            return failure("Local operation storage is unavailable. Check permissions and restart the app.", 503)

    def body(expected, *alternatives):
        if request.mimetype != "application/json":
            raise AppError("Expected a JSON request.", 415)

        def unique(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError("Duplicate field")
                value[key] = item
            return value

        try:
            value = json.loads(request.get_data(), object_pairs_hook=unique)
        except (ValueError, UnicodeDecodeError) as error:
            raise AppError("Malformed JSON request.", 400) from error
        if type(value) is not dict or set(value) not in (expected, *alternatives):
            raise AppError("Unexpected or missing request fields.", 400)
        return value

    @app.get("/")
    def recording_page():
        return render_template("record.html", csrf_token=token, udp_port=runtime.udp_port)

    @app.get("/analysis")
    @app.get("/analysis/<capture_id>")
    def analysis_page(capture_id=None):
        if capture_id is None:
            return render_template("analysis.html")
        if not ID.fullmatch(capture_id):
            abort(404)
        # Choosing laps starts analyses from this page, so it carries the mutation token.
        return render_template("lap_selection.html", capture_id=capture_id, csrf_token=token)

    library = LibraryService(runtime.library_database)

    def workspace_capture(digest):
        """The verified recording in this app that a result came from (read-only).

        Returns (capture, lookup) where lookup is "found", "not_found" or "unavailable"
        (app storage could not be read): the workspace then omits the recording identity.
        """
        try:
            with closing(runtime._connect()) as db:
                row = db.execute(
                    "SELECT c.id, c.basename, c.display_name FROM captures c "
                    "JOIN capture_verifications v ON v.capture_id = c.id "
                    "WHERE v.sha256 = ? AND v.status = 'verified' ORDER BY c.basename LIMIT 1",
                    (digest,)).fetchone()
        except (AppError, sqlite3.Error, OSError):
            return None, "unavailable"
        return (None, "not_found") if row is None else (dict(row), "found")

    def workspace_track(bundle_id):
        """The selected corner-catalog layout from the verified analysis.json, if any."""
        entry = library.get_artifact(bundle_id, "analysis.json", manifested_only=True)
        if entry is None:
            return None
        try:
            document = json.loads(_artifact_bytes(entry, "analysis.json"))
        except (HTTPException, ValueError, OSError):
            # A changed or unreadable document: show metre labels rather than guess names.
            return None
        return (document.get("corner_catalog") or {}).get("selected_track")

    def report_navigable(bundle_id):
        """Whether this result's verified report accepts chart-range links (newer reports only)."""
        entry = library.get_artifact(bundle_id, "report.html", manifested_only=True)
        try:
            return entry is not None and REPORT_NAVIGATION_MARKER in _artifact_bytes(entry, "report.html")
        except (HTTPException, OSError):
            return False

    @app.get("/workspace/<bundle_id>")
    def workspace_page(bundle_id):
        """One analysis result: identity, canonical values and findings outside, the verified report inside."""
        if _DIGEST.fullmatch(bundle_id) is None:
            abort(404)
        session = library.get_session(bundle_id)
        if session is None or library.get_artifact(bundle_id, "report.html", manifested_only=True) is None:
            abort(404, description="This analysis result is not available.")
        times = {lap.number: lap.official_lap_time_ms for lap in library.list_laps(bundle_id)}
        comparisons = library.list_comparisons(bundle_id)
        reference = comparisons[0]["reference_lap"] if comparisons else None
        laps = [{"number": item["comparison_lap"], "delta": f"{item['official_delta_s']:+.3f} s",
                 "sectors": [seconds(value, signed=True) or "Unavailable" for value in item.get("sector_deltas_s") or ()],
                 "time": format_lap_time(times[item["comparison_lap"]]) if times.get(item["comparison_lap"]) else None}
                for item in comparisons]
        capture, lookup = workspace_capture(session.capture_sha256)
        change = None
        if capture is not None and reference is not None:
            change = url_for("analysis_page", capture_id=capture["id"], reference=reference,
                             compare=",".join(str(lap["number"]) for lap in sorted(laps, key=lambda lap: lap["number"])))
        frame_url = url_for("artifact", bundle_id=bundle_id, name="report.html", embed=1)
        navigable = report_navigable(bundle_id)

        def chart_link(lap, index):
            return f"{frame_url}#comparison={lap}&region={index}" if navigable else None

        response_ = app.make_response(render_template(
            "workspace.html", session=session.summary, capture=capture, capture_lookup=lookup, change_url=change,
            reference=reference, reference_time=format_lap_time(times[reference]) if times.get(reference) else None,
            laps=laps, motion=library.get_motion(bundle_id), corners=bool(library.list_corners(bundle_id)),
            frame_url=frame_url, navigable=navigable,
            findings=workspace_findings(comparisons, library.get_consistency(bundle_id), workspace_track(bundle_id),
                                       chart_link)))
        # Own-app scripts plus only same-origin frames; the frame itself keeps the artifact sandbox.
        response_.headers["Content-Security-Policy"] = APP_CSP + "; frame-src 'self'"
        return response_

    @app.get("/api/app/v1/status")
    def status():
        return run(lambda: response({"job": runtime.status()}))

    @app.get("/api/app/v1/jobs/<job_id>")
    def job_status(job_id):
        def read():
            job = runtime.status(job_id)
            if job is None:
                raise AppError("Operation not found.", 404)
            return response({"job": job})
        return run(read)

    @app.get("/api/app/v1/captures")
    def captures():
        return run(lambda: response(inventory.list()))

    @app.post("/api/app/v1/captures/<capture_id>/name")
    def rename_capture(capture_id):
        return run(lambda: response({"capture": inventory.rename(capture_id, body({"display_name"})["display_name"])}))

    @app.post("/api/app/v1/captures/<capture_id>/archive")
    def archive_capture(capture_id):
        return run(lambda: response({"capture": inventory.set_archived(capture_id, body({"archived"})["archived"])}))

    @app.post("/api/app/v1/captures/<capture_id>/verify")
    def verify_capture(capture_id):
        def create():
            job = inventory.verify(capture_id, body({"request_id"})["request_id"])
            return response({"job": job}, 200 if job["state"] in TERMINAL else 202)
        return run(create)

    @app.get("/api/app/v1/captures/<capture_id>/laps")
    def capture_laps(capture_id):
        return run(lambda: response(analysis.laps(capture_id)))

    @app.post("/api/app/v1/captures/<capture_id>/analyze")
    def analyze_capture(capture_id):
        def create():
            # Without lap fields: the first (default) analysis. With them: a chosen selection.
            value = body({"request_id"}, {"request_id", "reference_lap", "comparison_laps"})
            selection = (value["reference_lap"], value["comparison_laps"]) if "reference_lap" in value else None
            outcome = analysis.start(capture_id, value["request_id"], selection)
            job = outcome["job"]
            return response(outcome, 200 if job is None or job["state"] in TERMINAL else 202)
        return run(create)

    @app.post("/api/app/v1/<kind>")
    def start(kind):
        def create():
            value = body({"request_id"})
            job = runtime.start(kind, value["request_id"])
            return response({"job": job}, 200 if job["state"] in TERMINAL else 202)
        return run(create)

    @app.post("/api/app/v1/jobs/<job_id>/stop")
    def stop(job_id):
        def cancel():
            body(set())
            job = runtime.stop(job_id)
            return response({"job": job}, 200 if job["state"] in TERMINAL else 202)
        return run(cancel)

    @app.get("/api/app/v1/instance")
    def app_instance():
        # Identity only, so the launcher can tell this app from another program on the port.
        return response({"app": APP_NAME, "instance": instance})

    @app.post("/api/app/v1/shutdown")
    def shutdown():
        def stop_server():
            body(set())
            request_stop = app.extensions.get("request_shutdown")
            if request_stop is None:
                raise AppError("This app was not started by the launcher or f1-telemetry-app; stop it where it runs.", 409)
            job = runtime.status()
            if (job is not None and job["state"] not in TERMINAL) or runtime.background_status() is not None:
                raise AppError("An operation is running. Stop or cancel it first, then quit the app.", 409)
            request_stop()
            return response({"stopping": True}, 202)
        return run(stop_server)

    register_settings(app, runtime, token=token, run=run, body=body, response=response)
    return app


def write_server_file(runtime: RecordingRuntime, app, url: str, port: int) -> Path:
    """Owner-only description of this running server for the launcher (atomic replace)."""
    path = runtime.state_dir / SERVER_FILE
    temporary = runtime.state_dir / f".{SERVER_FILE}.{os.getpid()}.tmp"
    safe_path(path)
    safe_path(temporary)
    identity = app.extensions["app_instance"]
    document = {"schema_version": 1, "app": APP_NAME, "instance": identity["instance"], "url": url, "port": port,
                "pid": os.getpid(), "csrf_token": identity["csrf_token"]}
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(document, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    return path


def remove_server_file(path: Path, instance: str) -> None:
    """Remove the server file only while it still describes this run."""
    try:
        if json.loads(path.read_text(encoding="utf-8")).get("instance") == instance:
            path.unlink()
    except (OSError, ValueError, AttributeError):
        pass


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the local F1 25 recording app.")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--host", choices=("127.0.0.1", "localhost", "::1"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    # Without --udp-port the port saved in Settings is used (default 20777).
    parser.add_argument("--udp-port", type=int, default=None)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("HTTP port must be between 1 and 65535")
    runtime = None
    server = None
    server_file = None
    stopped = threading.Event()
    previous = {}
    try:
        runtime = RecordingRuntime(args.data_dir, udp_port=args.udp_port)
        app = create_app(runtime)
        server = make_server("127.0.0.1" if args.host == "localhost" else args.host,
                             args.port, app, threaded=True)
        server.timeout = 0.2
        for name in (signal.SIGINT, signal.SIGTERM):
            previous[name] = signal.signal(name, lambda signum, frame: stopped.set())
        app.extensions["request_shutdown"] = stopped.set
        url = f"http://{'[::1]' if args.host == '::1' else '127.0.0.1'}:{args.port}"
        server_file = write_server_file(runtime, app, url, args.port)
        print(f"Local telemetry app: {url}", flush=True)
        while not stopped.is_set():
            server.handle_request()
        print("Local telemetry app stopped.", flush=True)
    except (AppError, OSError, sqlite3.Error, ValueError) as error:
        raise SystemExit(f"Could not start the local app: {error}") from error
    finally:
        if server_file is not None:
            remove_server_file(server_file, app.extensions["app_instance"]["instance"])
        if runtime is not None:
            runtime.close()
        if server is not None:
            server.server_close()
        for name, handler in previous.items():
            signal.signal(name, handler)


if __name__ == "__main__":
    main()
