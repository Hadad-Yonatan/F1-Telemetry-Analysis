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
from typing import Sequence

from f1_telemetry.app_runtime import ID, TERMINAL, AppError, safe_path


KIND = "analyze"
STAGING_DIRECTORY = "analysis-jobs"
BUNDLE_DIRECTORY = "analysis"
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
# Engine refusals with a plainer explanation; others are shown with the engine's reason.
REJECTIONS = {"capture has no normalized player samples":
              "This recording has no lap telemetry to analyse. Nothing was saved."}
CHANGED = "The recording changed since it was verified. Verify it again, then analyse."


def staging_root(runtime) -> Path:
    return runtime.state_dir / STAGING_DIRECTORY


def bundle_root(runtime) -> Path:
    return runtime.root / BUNDLE_DIRECTORY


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
                _set_capture_state(db, job["capture_id"], "failed")
            else:
                job.update(state="ready", message="Analysis ready. Its result was recovered after the app restarted.")
                _set_capture_state(db, job["capture_id"], "ready")
        else:
            job.update(state="interrupted", message="The app stopped before this analysis finished. "
                       "Nothing was saved; analyse the recording again when you are ready.")
            _set_capture_state(db, job["capture_id"], "interrupted")
        runtime._write(db, job)


class CaptureAnalysis:
    """Start, supervise and publish analyses for the runtime's managed recordings."""

    def __init__(self, runtime, inventory):
        self.runtime = runtime
        self.inventory = inventory

    def _eligible(self, capture_id):
        """The verified file to analyse, or an AppError explaining why not."""
        runtime = self.runtime
        with closing(runtime._connect()) as db:
            basename = self.inventory._capture(db, capture_id)["basename"]
            row = db.execute("SELECT status, support, device, inode, size_bytes, modified_unix_ns, sha256 "
                             "FROM capture_verifications WHERE capture_id=?", (capture_id,)).fetchone()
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
        bundles = self.inventory._bundles({row["sha256"]})
        if bundles is None:
            raise AppError("The analysis library is unavailable. Check permissions and restart the app.", 503)
        if bundles.get(row["sha256"]):
            raise AppError("This recording already has an analysis. Open it from its row.", 409)
        return basename, row["sha256"]

    def start(self, capture_id, request_id):
        if not isinstance(capture_id, str) or not ID.fullmatch(capture_id):
            raise AppError("Invalid recording identifier.", 400)
        if not isinstance(request_id, str) or not ID.fullmatch(request_id):
            raise AppError("Expected a valid request identifier.", 400)
        previous = self.runtime._load(request_id=request_id)
        if previous is not None:
            # A retried request returns its original operation before any other check.
            return self.runtime.start_background(KIND, request_id, capture_id, {}, None)
        basename, digest = self._eligible(capture_id)
        fields = dict(state="analysing", stage="Starting analysis", basename=basename, sha256=digest,
                      message="Analysing. You can leave this page; the analysis keeps running.",
                      bundle_id=None, worker_pid=None, pending_import=False)
        return self.runtime.start_background(
            KIND, request_id, capture_id, fields,
            lambda job, stop, update, lease: self._run(job, stop, update, lease), with_lease=True)

    # -- parent supervision --------------------------------------------------

    def _spawn(self, job, lease, staging):
        read_end, write_end = os.pipe()
        try:
            command = [sys.executable, "-m", "f1_telemetry.app_analysis",
                       "--capture", str(self.runtime.captures / job["basename"]),
                       "--staging", str(staging), "--lock", str(self.runtime.operation_lock),
                       "--lease-fd", str(lease.fd), "--parent-fd", str(read_end)]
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
            message = REJECTIONS.get(detail, f"This recording could not be analysed: {detail}.")
            return "failed", message, self._persist(job, "failed")
        if event != "done" or process.returncode != 0:
            return "failed", "The analysis stopped unexpectedly. Nothing was saved; retry the analysis.", \
                self._persist(job, "failed")
        return self._publish(job, stop, update, staging / "bundle")

    def _persist(self, job, state):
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
        try:
            if os.path.lexists(target):
                # Same analysis bytes already published (identity is the analysis digest).
                _verified(target, bundle.bundle_id)
            else:
                os.rename(staged, target)
        except (OSError, ValueError):
            return "failed", "The result could not be saved. Check disk space and permissions, then retry.", \
                self._persist(job, "failed")
        try:
            _import(runtime, target)
        except (OSError, ValueError, sqlite3.Error):
            update(pending_import=True)
            return "error", ("The result was saved but could not be added to the library. Restart the app to "
                             "finish adding it; the recording will not be analysed again."), None
        return "ready", "Analysis ready.", self._persist(job, "ready")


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
        result = analyze_capture(args.capture, motion="auto", session_policy="time-trial")
        _emit(event="stage", stage="Writing results")
        write_analysis_bundle(result, args.staging / "bundle")
    except ValueError as error:
        message = str(error)
        _emit(event="no_laps" if message in NO_LAPS_ERRORS else "rejected", detail=message)
        return 0
    except Exception as error:  # Reported to the parent as a failed analysis.
        _emit(event="failed", detail=type(error).__name__)
        return 1
    _emit(event="done")
    return 0


if __name__ == "__main__":
    raise SystemExit(child_main())
