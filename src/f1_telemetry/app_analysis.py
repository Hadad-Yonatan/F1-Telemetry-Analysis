"""Browser-started analysis of one verified Time Trial recording.

The engine runs in a spawned child process (``python -m f1_telemetry.app_analysis``)
that writes only inside a job-owned staging directory. The child shares the
parent's operation lease (the same open file description, so the lock outlives
the parent while the child is alive) and confirms it holds that lease before any
work. A parent-liveness pipe that the parent never writes to gives the child EOF
when the parent exits or cancels; the child then exits immediately.

Only the parent publishes. It serialises cancellation against publication with
``RecordingRuntime.begin_finishing``: a cancel accepted before that point means
no result is published, and after it the job is durably "finishing" with its
bundle identity, so a crash between rename and library import is reconciled
once on the next start (``reconcile_analysis_jobs``) and analysis never reruns.

After the first analysis the user may choose any eligible reference lap and a
non-empty set of other eligible laps. Each distinct (recording, reference,
comparison set, engine) is its own immutable result: the bundle identity is the
digest of the analysis bytes, and an identical request returns the result that
already exists (or the operation already producing it) instead of a duplicate.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import NamedTuple, Sequence
from urllib.parse import quote

from f1_telemetry.app_runtime import ID, TERMINAL, AppError, safe_path


KIND = "analyze"
STAGING_DIRECTORY = "analysis-jobs"
BUNDLE_DIRECTORY = "analysis"
# The app-managed verified analysis cache (derived data only; see docs/analysis-cache-v1.md).
CACHE_DIRECTORY = "cache"
CACHE_OUTCOMES = ("hit", "miss", "off")
# Test-only: while the named file exists the child pauses before analysing.
TEST_HOLD_ENV = "F1_TELEMETRY_ANALYSIS_TEST_HOLD"
EXIT_LEASE, EXIT_PARENT = 3, 4
BUNDLE_ID = re.compile(r"[0-9a-f]{64}")

NO_LAPS_ERRORS = ("capture has no eligible laps", "at least one comparison lap is required")
NO_LAPS = ("No comparable laps: analysis needs at least two valid, complete laps "
           "(the fastest as reference and at least one to compare). Nothing was saved.")
NOT_ANALYSABLE = {
    "unsupported_session_mode": "Only Time Trial recordings can be analysed.",
    "multiple_sessions": "This recording contains more than one session, which can't be analysed. "
                         "Analysis never uses part of a recording.",
    "unknown": "No session information was recorded, so this recording can't be analysed.",
}


class Rejection(NamedTuple):
    """A deterministic engine refusal: the same verified bytes and engine always give it."""
    pattern: str  # The engine's ValueError text (re.fullmatch).
    outcome: str  # The recording's analysis state: "no_laps" or "unsupported" (Not analysable).
    note: str  # The short reason shown in the recording's row.
    message: str  # The full explanation.


# Engine refusals that analysing again with the same engine can never change. A first analysis
# that ends in one is a lasting outcome of the recording's verified bytes and the engine version,
# persisted as ``rejected:<algorithm version>:<code>:<sha256>`` in captures.analysis_state and
# never offered for retry. Any other refusal or failure stays a retryable "failed" analysis.
REJECTIONS = {
    "no_lap_telemetry": Rejection(
        r"capture has no normalized player samples", "no_laps", "No lap telemetry recorded",
        "This recording has no lap telemetry to analyse, so analysing it again can't help. Nothing was saved."),
    "no_lap_history": Rejection(
        r"capture has no player Session History packet", "no_laps", "No lap times recorded",
        "This recording has no official lap times from the game, so it can't be analysed. Nothing was saved."),
    "no_comparable_conditions": Rejection(
        r"no eligible comparison within a complete condition cohort;.*", "no_laps",
        "No two laps in the same conditions",
        "No comparable laps: no two valid laps were driven in the same recorded conditions, so none can "
        "be compared. Nothing was saved."),
    "no_player_session": Rejection(
        r"capture has no Session packet for the player session", "unsupported", "No player session data",
        "This recording has no session data for the player's car, so it can't be analysed. Nothing was saved."),
    "not_time_trial": Rejection(
        r"unsupported F1 25 session type \d+; no session policy applies|session type \d+ is .+, not requested .+",
        "unsupported", "Only Time Trial can be analysed", NOT_ANALYSABLE["unsupported_session_mode"]
        + " Nothing was saved."),
    "incomplete_lap_trace": Rejection(
        r"lap \d+ has too few usable samples|lap \d+ trace ends at .+ m, before the finish", "unsupported",
        "Lap telemetry incomplete",
        "Telemetry for one of this recording's valid laps is incomplete, so it can't be analysed. "
        "Nothing was saved."),
    "lap_timing_mismatch": Rejection(
        r"lap \d+ finish delta differs from the official lap-time difference", "unsupported",
        "Lap timing doesn't match telemetry",
        "This recording's lap telemetry doesn't match the game's official lap times, so it can't be "
        "analysed. Nothing was saved."),
}
REJECTED_PREFIX = "rejected"


def rejection_code(detail: str) -> str | None:
    """The code of a deterministic engine refusal, or None for anything else."""
    return next((code for code, rejection in REJECTIONS.items() if re.fullmatch(rejection.pattern, detail)), None)


def rejected_state(code: str, digest: str) -> str:
    return f"{REJECTED_PREFIX}:{_algorithm_version()}:{code}:{digest}"


def rejection(analysis_state, digest) -> Rejection | None:
    """The lasting refusal recorded for these verified bytes and this engine, if any.

    A refusal recorded for other bytes (the file changed and was verified
    again) or by another engine version (or in an older format) no longer
    applies, so the recording can be analysed again.
    """
    if not isinstance(analysis_state, str) or not digest:
        return None
    parts = analysis_state.split(":")
    if len(parts) != 4:
        return None
    prefix, version, code, recorded = parts
    if prefix != REJECTED_PREFIX or recorded != digest or version != _algorithm_version():
        return None
    return REJECTIONS.get(code)


CHANGED = "The recording changed since it was verified. Verify it again, then analyse."
QUARANTINE_PREFIX = ".quarantine-"
# The engine's lap exclusion reasons in plain words; unknown reasons are shown as given.
LAP_REASONS = {
    "eligible": "Valid, complete lap",
    "incomplete": "Not a complete lap: the lap was not finished or its timing is missing",
    "officially invalid": "The game marked this lap invalid (for example for track limits)",
    "incomplete timed trace": "Telemetry for this lap is incomplete, so it can't be compared",
}
FIRST = "Analyse this recording first. Its laps can be chosen once the first analysis is ready."


def lap_reason(reason) -> str:
    text = str(reason or "").strip()
    return LAP_REASONS.get(text, text[:1].upper() + text[1:] if text else "Not eligible")


def format_lap_time(milliseconds: int) -> str:
    minutes, remainder = divmod(int(milliseconds), 60_000)
    return f"{minutes}:{remainder / 1000:06.3f}"


def _algorithm_version() -> str:
    from f1_telemetry.lap_analysis import DEFAULT_ANALYSIS_CONFIG

    return DEFAULT_ANALYSIS_CONFIG.algorithm_version


def staging_root(runtime) -> Path:
    return runtime.state_dir / STAGING_DIRECTORY


def bundle_root(runtime) -> Path:
    return runtime.root / BUNDLE_DIRECTORY


def cache_root(runtime) -> Path:
    """The fixed cache directory; the cache itself refuses it if it is not a real directory."""
    return runtime.root / CACHE_DIRECTORY


def _ensure_directory(path: Path) -> Path:
    safe_path(path)
    path.mkdir(mode=0o700, exist_ok=True)
    safe_path(path)
    if not path.is_dir():
        raise AppError("The local data directory is not usable.")
    return path


def _remove_owned(path: Path) -> None:
    """Delete one job-owned staging directory, never following a link out of it."""
    try:
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path, ignore_errors=True)


def clean_staging(runtime) -> None:
    """Remove staging left by finished jobs. Callers hold the operation lease."""
    root = staging_root(runtime)
    try:
        safe_path(root)
        entries = list(os.scandir(root))
    except (FileNotFoundError, AppError):
        return
    for entry in entries:
        # Only directories named by a job identifier are ours.
        if ID.fullmatch(entry.name):
            job = runtime._load(job_id=entry.name)
            if job is None or job["state"] in TERMINAL:
                _remove_owned(root / entry.name)


def _import(runtime, path: Path) -> None:
    from f1_telemetry.library import import_bundles

    import_bundles(runtime.library_database, [path])


def _verified(path: Path, bundle_id: str | None = None):
    from f1_telemetry.bundle import verify_bundle

    bundle = verify_bundle(path)
    if bundle_id is not None and bundle.bundle_id != bundle_id:
        raise ValueError("bundle identity changed")
    return bundle


def _set_capture_state(db, capture_id, state):
    db.execute("UPDATE captures SET analysis_state=? WHERE id=?", (state, capture_id))


def reconcile_analysis_jobs(runtime, db) -> None:
    """Resolve analysis jobs left unfinished by a stopped server, exactly once.

    Called inside the startup transaction while holding the operation lease. A
    durably "finishing" job (or one whose library import failed) whose final
    bundle verifies under its recorded identity is imported; everything else
    unfinished becomes interrupted. Nothing is ever re-analysed.
    """
    for row in db.execute("SELECT snapshot FROM jobs WHERE kind=?", (KIND,)).fetchall():
        job = json.loads(row["snapshot"])
        pending = job["state"] == "finishing" or job.get("pending_import")
        if job["state"] in TERMINAL and not pending:
            continue
        job.update(stage=None, pending_import=False)
        if pending and isinstance(job.get("bundle_id"), str) and BUNDLE_ID.fullmatch(job["bundle_id"]):
            try:
                path = bundle_root(runtime) / job["bundle_id"]
                safe_path(path)
                _verified(path, job["bundle_id"])
                _import(runtime, path)
            except (OSError, ValueError, sqlite3.Error, AppError):
                job.update(state="failed", message="The analysis was interrupted while saving its result and "
                           "the result could not be recovered. Analyse the recording again.")
            else:
                job.update(state="ready", message="Analysis ready. Its result was recovered after the app restarted.")
        else:
            job.update(state="interrupted", message="The app stopped before this analysis finished. "
                       "Nothing was saved; analyse the recording again when you are ready.")
        # A chosen-laps run never relabels a recording that already has results,
        # unless it recovered a ready result (as when it finishes normally).
        if job.get("reference_lap") is None or job["state"] == "ready":
            _set_capture_state(db, job["capture_id"], job["state"])
        runtime._write(db, job)


class CaptureAnalysis:
    """Start, supervise and publish analyses for the runtime's managed recordings."""

    def __init__(self, runtime, inventory):
        self.runtime = runtime
        self.inventory = inventory

    def _eligible(self, capture_id, *, rerun=False):
        """The verified file to analyse, or an AppError explaining why not.

        A first analysis needs a recording without results; a chosen lap
        selection (``rerun``) needs the first analysis to exist already.
        """
        runtime = self.runtime
        with closing(runtime._connect()) as db:
            basename = self.inventory._capture(db, capture_id)["basename"]
            row = db.execute("SELECT v.status, v.support, v.device, v.inode, v.size_bytes, v.modified_unix_ns, "
                             "v.sha256, c.analysis_state FROM capture_verifications v "
                             "JOIN captures c ON c.id = v.capture_id WHERE v.capture_id=?", (capture_id,)).fetchone()
        if basename in self.inventory._excluded():
            raise AppError("This recording is still being written. Stop it before analysing.", 409)
        if row is None:
            raise AppError("Verify this recording before analysing it.", 409)
        if row["status"] != "verified":
            raise AppError("This recording failed verification, so it can't be analysed.", 409)
        if row["support"] != "time_trial":
            raise AppError(NOT_ANALYSABLE.get(row["support"], "This recording can't be analysed: its session "
                                              "data is not a single valid Time Trial."), 409)
        path = runtime.captures / basename
        try:
            info = os.stat(path, follow_symlinks=False)
        except FileNotFoundError as error:
            raise AppError("The recording file is missing.", 404) from error
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino, info.st_size, str(info.st_mtime_ns)) != (
                row["device"], row["inode"], row["size_bytes"], row["modified_unix_ns"]):
            raise AppError(CHANGED, 409)
        if not rerun:
            refused = rejection(row["analysis_state"], row["sha256"])
            if refused is not None:
                raise AppError(refused.message, 409)
            bundles = self.inventory._bundles({row["sha256"]})
            if bundles is None:
                raise AppError("The analysis library is unavailable. Check permissions and restart the app.", 503)
            if bundles.get(row["sha256"]):
                raise AppError("This recording already has an analysis. Open it from its row.", 409)
        return basename, row["sha256"]

    # -- lap selection -----------------------------------------------------------

    def _verified_digest(self, capture_id):
        if not isinstance(capture_id, str) or not ID.fullmatch(capture_id):
            raise AppError("Invalid recording identifier.", 400)
        with closing(self.runtime._connect()) as db:
            capture = self.inventory._capture(db, capture_id)
            row = db.execute("SELECT v.status, v.support, v.sha256, c.analysis_state FROM capture_verifications v "
                             "JOIN captures c ON c.id = v.capture_id WHERE v.capture_id=?", (capture_id,)).fetchone()
        if row is None or row["status"] != "verified" or row["support"] != "time_trial":
            raise AppError(FIRST, 409)
        return capture, row["sha256"], rejection(row["analysis_state"], row["sha256"])

    def _library(self, digest):
        """Current-engine results for one recording, read-only from the library index.

        Returns ``(laps, results)``: the engine's lap eligibility (a property of
        the recording, the same in every result) and the results this app
        published, each with its reference and comparison laps. Only bundles in
        the app's managed analysis folder count as existing results, because
        only those are known to come from this app's fixed engine options.
        """
        uri = f"file:{quote(str(self.runtime.library_database))}?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as db:
                bundles = db.execute("SELECT bundle_id, root FROM bundles WHERE capture_sha256=? "
                                     "AND algorithm_version=? ORDER BY bundle_id",
                                     (digest, _algorithm_version())).fetchall()
                managed = [bundle_id for bundle_id, root in bundles
                           if Path(root) == bundle_root(self.runtime) / bundle_id]
                source = (managed or [bundle_id for bundle_id, _ in bundles] or [None])[0]
                laps = [] if source is None else db.execute(
                    "SELECT lap_number, eligible, official_lap_time_ms, lap_json FROM laps "
                    "WHERE bundle_id=? ORDER BY lap_number", (source,)).fetchall()
                results = []
                for bundle_id in managed:
                    pairs = db.execute("SELECT reference_lap, comparison_lap FROM comparisons WHERE bundle_id=? "
                                       "ORDER BY comparison_lap", (bundle_id,)).fetchall()
                    if pairs and len({reference for reference, _ in pairs}) == 1:
                        results.append({"bundle_id": bundle_id, "reference_lap": pairs[0][0],
                                        "comparison_laps": [lap for _, lap in pairs]})
        except sqlite3.Error as error:
            raise AppError("The analysis library is unavailable. Check permissions and restart the app.",
                           503) from error
        rows = []
        for number, eligible, time_ms, document in laps:
            try:
                reason = json.loads(document).get("reason")
            except (ValueError, AttributeError):
                reason = None
            rows.append({"lap_number": number, "eligible": bool(eligible), "lap_time_ms": time_ms,
                         # An unfinished lap has no official time: say so rather than show 0:00.000.
                         "lap_time": format_lap_time(time_ms) if time_ms > 0 else None, "reason": reason,
                         "explanation": lap_reason("eligible" if eligible else reason)})
        return rows, results

    @staticmethod
    def _default(laps):
        """The engine's default: the fastest eligible lap against every other eligible lap."""
        eligible = [lap for lap in laps if lap["eligible"]]
        if len(eligible) < 2:
            return None
        reference = min(eligible, key=lambda lap: (lap["lap_time_ms"], lap["lap_number"]))["lap_number"]
        return {"reference_lap": reference,
                "comparison_laps": [lap["lap_number"] for lap in eligible if lap["lap_number"] != reference]}

    def laps(self, capture_id):
        """Every lap with its time and eligibility, the default selection and existing results."""
        capture, digest, refused = self._verified_digest(capture_id)
        laps, results = self._library(digest)
        if not laps:
            raise AppError(refused.message if refused else FIRST, 409)
        default = self._default(laps)
        for result in results:
            result["default"] = default is not None and result["reference_lap"] == default["reference_lap"] \
                and result["comparison_laps"] == default["comparison_laps"]
        job = self.runtime.background_status()
        return {"capture": {"id": capture["id"], "basename": capture["basename"],
                            "display_name": self._display_name(capture["id"])},
                "laps": laps, "default": default, "results": results, "job": job,
                "recovering": self.runtime.recovering, "algorithm_version": _algorithm_version()}

    def _display_name(self, capture_id):
        with closing(self.runtime._connect()) as db:
            row = db.execute("SELECT display_name FROM captures WHERE id=?", (capture_id,)).fetchone()
        return row["display_name"] if row else None

    @staticmethod
    def _selection(laps, reference, comparisons):
        """Validate a chosen selection against this recording's laps; canonical order."""
        def number(value):
            return type(value) is int and 0 < value < 1000

        if not number(reference):
            raise AppError("Choose the reference lap by its lap number.", 400)
        if type(comparisons) is not list or not all(number(lap) for lap in comparisons):
            raise AppError("Choose the laps to compare as a list of lap numbers.", 400)
        if not comparisons:
            raise AppError("Choose at least one lap to compare with the reference.", 422)
        if len(set(comparisons)) != len(comparisons):
            raise AppError("Each lap can be compared only once.", 422)
        if reference in comparisons:
            raise AppError(f"Lap {reference} is the reference, so it can't also be compared with itself.", 422)
        known = {lap["lap_number"]: lap for lap in laps}
        for role, lap in [("reference", reference)] + [("comparison", lap) for lap in comparisons]:
            if lap not in known:
                raise AppError(f"Lap {lap} is not part of this recording.", 422)
            if not known[lap]["eligible"]:
                use = "the reference" if role == "reference" else "compared"
                raise AppError(f"Lap {lap} can't be {use}: {known[lap]['explanation']}.", 422)
        return reference, sorted(comparisons)

    def start(self, capture_id, request_id, selection=None):
        """Start an analysis, or return what an identical earlier request produced.

        Returns ``{"job": ...}`` for an operation, or ``{"job": None, "result": ...}``
        when the requested selection already has a result.
        """
        if not isinstance(capture_id, str) or not ID.fullmatch(capture_id):
            raise AppError("Invalid recording identifier.", 400)
        if not isinstance(request_id, str) or not ID.fullmatch(request_id):
            raise AppError("Expected a valid request identifier.", 400)
        previous = self.runtime._load(request_id=request_id)
        if previous is not None:
            # A retried request returns its original operation before any other check.
            return {"job": self.runtime.start_background(KIND, request_id, capture_id, {}, None)}
        chosen = {}
        if selection is None:
            basename, digest = self._eligible(capture_id)
        else:
            basename, digest = self._eligible(capture_id, rerun=True)
            laps, results = self._library(digest)
            if not laps:
                raise AppError(FIRST, 409)
            reference, comparisons = self._selection(laps, *selection)
            for result in results:
                if (result["reference_lap"], result["comparison_laps"]) == (reference, comparisons):
                    try:
                        # Only a result that still verifies on disk is reused; a damaged
                        # one is re-run, and publication sets the damaged copy aside.
                        _verified(bundle_root(self.runtime) / result["bundle_id"], result["bundle_id"])
                    except (OSError, ValueError):
                        break
                    return {"job": None, "result": {**result, "message": "This selection already has a result."}}
            active = self.runtime.background_status()
            if active and active["kind"] == KIND and active["capture_id"] == capture_id and \
                    (active.get("reference_lap"), active.get("comparison_laps")) == (reference, comparisons):
                return {"job": active}
            chosen = dict(reference_lap=reference, comparison_laps=comparisons)
        fields = dict(state="analysing", stage="Starting analysis", basename=basename, sha256=digest,
                      message="Analysing. You can leave this page; the analysis keeps running.",
                      bundle_id=None, worker_pid=None, pending_import=False, **chosen)
        return {"job": self.runtime.start_background(
            KIND, request_id, capture_id, fields,
            lambda job, stop, update, lease: self._run(job, stop, update, lease), with_lease=True)}

    # -- parent supervision --------------------------------------------------

    def _spawn(self, job, lease, staging):
        read_end, write_end = os.pipe()
        try:
            command = [sys.executable, "-m", "f1_telemetry.app_analysis",
                       "--capture", str(self.runtime.captures / job["basename"]),
                       "--staging", str(staging), "--lock", str(self.runtime.operation_lock),
                       "--lease-fd", str(lease.fd), "--parent-fd", str(read_end),
                       "--cache-dir", str(cache_root(self.runtime))]
            if job.get("reference_lap") is not None:
                command += ["--reference", str(job["reference_lap"]),
                            "--compare", ",".join(str(lap) for lap in job["comparison_laps"])]
            process = subprocess.Popen(command, pass_fds=(lease.fd, read_end), stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=staging,
                                       text=True, encoding="utf-8")
        except BaseException:
            os.close(write_end)
            raise
        finally:
            os.close(read_end)
        return process, write_end

    def _run(self, job, stop, update, lease):
        runtime = self.runtime
        try:
            staging = _ensure_directory(staging_root(runtime)) / job["id"]
            staging.mkdir(mode=0o700)
            runtime._check_directories()
        except (OSError, AppError):
            return "failed", "The analysis could not prepare its working folder. Check disk space and permissions.", \
                self._persist(job, "failed")
        try:
            return self._supervise(job, stop, update, lease, staging)
        finally:
            # The child is reaped by now, so nothing else writes in its staging.
            _remove_owned(staging)

    def _supervise(self, job, stop, update, lease, staging):
        try:
            process, liveness = self._spawn(job, lease, staging)
        except OSError:
            return "failed", "The analysis worker could not start. Retry the analysis.", self._persist(job, "failed")
        update(worker_pid=process.pid, stage="Analysing laps")
        events = []

        def read():
            for line in process.stdout:
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(value, dict):
                    continue
                if value.get("event") == "stage" and isinstance(value.get("stage"), str):
                    update(stage=value["stage"][:80])
                else:
                    events.append(value)

        reader = threading.Thread(target=read, name="analysis-events", daemon=True)
        reader.start()
        try:
            while True:
                try:
                    process.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if stop.is_set():
                    # EOF on the liveness pipe makes the child exit; escalate if it can't.
                    os.close(liveness)
                    liveness = None
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    break
        finally:
            if liveness is not None:
                os.close(liveness)
            if process.poll() is None:
                process.kill()
                process.wait()
            reader.join(timeout=5)
            process.stdout.close()
        if stop.is_set():
            return "cancelled", "Cancelled. Nothing from this run was saved.", None
        outcome = events[-1] if events else {}
        event = outcome.get("event")
        if process.returncode == EXIT_LEASE:
            return "failed", "The analysis worker could not hold the local operation lock. Retry the analysis.", \
                self._persist(job, "failed")
        if event == "no_laps":
            return "no_laps", NO_LAPS, self._persist(job, "no_laps")
        if event == "rejected":
            detail = str(outcome.get("detail", ""))[:200]
            code = rejection_code(detail)
            if code is None:
                return "failed", f"This recording could not be analysed: {detail}.", self._persist(job, "failed")
            # Lasting: the same bytes and engine always refuse, so the reason is kept, not retried.
            known = REJECTIONS[code]
            return "no_laps" if known.outcome == "no_laps" else "failed", known.message, \
                self._persist(job, rejected_state(code, job["sha256"]))
        if event != "done" or process.returncode != 0:
            return "failed", "The analysis stopped unexpectedly. Nothing was saved; retry the analysis.", \
                self._persist(job, "failed")
        if outcome.get("cache") in CACHE_OUTCOMES:
            # Informational only (whether verified cached intermediates were reused); never in results.
            update(cache=outcome["cache"])
        return self._publish(job, stop, update, staging / "bundle")

    def _persist(self, job, state):
        if job.get("reference_lap") is not None and state != "ready":
            return None
        capture_id = job["capture_id"]
        return lambda db: _set_capture_state(db, capture_id, state)

    def _publish(self, job, stop, update, staged):
        runtime = self.runtime
        try:
            bundle = _verified(staged)
        except (OSError, ValueError):
            return "failed", "The analysis produced an incomplete result. Nothing was saved; retry the analysis.", \
                self._persist(job, "failed")
        capture = bundle.document.get("capture")
        if not isinstance(capture, dict) or capture.get("sha256") != job["sha256"]:
            return "failed", CHANGED, None
        try:
            target_root = _ensure_directory(bundle_root(runtime))
            target = target_root / bundle.bundle_id
            # The single point after which cancellation is refused.
            if not runtime.begin_finishing(job, stop, bundle_id=bundle.bundle_id,
                                           stage="Finishing: saving and indexing the result"):
                return "cancelled", "Cancelled. Nothing from this run was saved.", None
        except (OSError, sqlite3.Error, AppError):
            return "failed", "The result could not be saved. Check disk space and permissions, then retry.", \
                self._persist(job, "failed")
        replaced = False
        try:
            if os.path.lexists(target):
                try:
                    # Same analysis bytes already published (identity is the analysis digest).
                    _verified(target, bundle.bundle_id)
                except (OSError, ValueError):
                    # A damaged copy under this identity: set it aside (never delete
                    # user data) inside the managed root, then publish the fresh one.
                    os.rename(target, target_root / f"{QUARANTINE_PREFIX}{bundle.bundle_id}-{job['id']}")
                    os.rename(staged, target)
                    replaced = True
            else:
                os.rename(staged, target)
        except OSError:
            return "failed", "The result could not be saved. Check disk space and permissions, then retry.", \
                self._persist(job, "failed")
        try:
            _import(runtime, target)
        except (OSError, ValueError, sqlite3.Error):
            update(pending_import=True)
            return "error", ("The result was saved but could not be added to the library. Restart the app to "
                             "finish adding it; the recording will not be analysed again."), None
        message = "Analysis ready."
        if replaced:
            message += " A damaged earlier copy of this result was set aside and replaced."
        return "ready", message, self._persist(job, "ready")


# -- child process -------------------------------------------------------------

def _hold_lease(lease_fd: int, lock: Path) -> bool:
    try:
        info = os.fstat(lease_fd)
        current = os.stat(lock, follow_symlinks=False)
        if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino) or not stat.S_ISREG(info.st_mode):
            return False
        # Non-blocking: succeeds only on the lease the parent handed over.
        fcntl.flock(lease_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _watch_parent(parent_fd: int) -> None:
    def watch():
        try:
            while os.read(parent_fd, 64):
                pass
        except OSError:
            pass
        os._exit(EXIT_PARENT)

    threading.Thread(target=watch, name="parent-liveness", daemon=True).start()


def _emit(**value) -> None:
    try:
        print(json.dumps(value), flush=True)
    except (OSError, ValueError):
        os._exit(EXIT_PARENT)


def child_main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Internal analysis worker for the local app.")
    parser.add_argument("--capture", type=Path, required=True)
    parser.add_argument("--staging", type=Path, required=True)
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--lease-fd", type=int, required=True)
    parser.add_argument("--parent-fd", type=int, required=True)
    parser.add_argument("--reference", type=int)
    parser.add_argument("--compare", type=lambda text: [int(lap) for lap in text.split(",")])
    parser.add_argument("--cache-dir", type=Path)
    args = parser.parse_args(argv)
    if not _hold_lease(args.lease_fd, args.lock):
        return EXIT_LEASE
    _watch_parent(args.parent_fd)
    hold = os.environ.get(TEST_HOLD_ENV)
    while hold and os.path.exists(hold):
        time.sleep(0.02)
    try:
        from f1_telemetry.analysis_output import write_analysis_bundle
        from f1_telemetry.lap_analysis import analyze_capture

        _emit(event="stage", stage="Analysing laps")
        # The existing engine defaults: fastest valid reference, all other laps,
        # bundled corner catalog, motion when available; strict Time Trial policy.
        # A chosen selection changes only the reference and comparison laps.
        selection = {}
        if args.reference is not None:
            selection = dict(reference_lap=args.reference, comparison_laps=args.compare)
        result, cache_outcome = _analyse(analyze_capture, args, selection)
        _emit(event="stage", stage="Writing results")
        write_analysis_bundle(result, args.staging / "bundle")
    except ValueError as error:
        message = str(error)
        _emit(event="no_laps" if message in NO_LAPS_ERRORS else "rejected", detail=message)
        return 0
    except Exception as error:  # Reported to the parent as a failed analysis.
        _emit(event="failed", detail=type(error).__name__)
        return 1
    _emit(event="done", cache=cache_outcome)
    return 0


def _analyse(analyze_capture, args, selection):
    """Analyse with the app's cache; without it if the cache cannot be opened.

    The cache only changes speed (byte-identical results). AnalysisCache.prepare
    already turns every load or store fault into a plain recompute, so the
    analysis runs exactly once: a genuine engine or capture failure is reported
    as it would be without the cache, never retried.
    """
    options = dict(motion="auto", session_policy="time-trial", **selection)
    cache = None
    if args.cache_dir is not None:
        try:
            from f1_telemetry.analysis_cache import AnalysisCache

            cache = AnalysisCache(args.cache_dir)
        except Exception:
            cache = None  # An unusable cache never stops the analysis.
    if cache is None:
        return analyze_capture(args.capture, **options), "off"
    result = analyze_capture(args.capture, cache=cache, **options)
    return result, cache.stats.last_outcome if cache.stats.last_outcome in CACHE_OUTCOMES else "miss"

if __name__ == "__main__":
    raise SystemExit(child_main())
