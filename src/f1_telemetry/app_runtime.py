"""Single-owner local recording operations and their durable metadata.

The receiver callback only updates memory. SQLite is written before starting a
job and after receiver closure, never in the packet-preservation callback.
"""

from __future__ import annotations

import copy
import fcntl
import json
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path

from f1_telemetry.capture import CaptureServiceError, record_capture
from f1_telemetry.probe import DEFAULT_PORT, bind_udp_socket, check_connection


ID = re.compile(r"[0-9a-f]{32}")
TERMINAL = ("saved", "completed", "cancelled", "timed_out", "buffer_full", "error", "interrupted")
RECORDING_KINDS = ("probe", "record")
APP_STATE_VERSION = 2

_SCHEMA_V1 = """
    CREATE TABLE IF NOT EXISTS captures (
        id TEXT PRIMARY KEY, basename TEXT UNIQUE NOT NULL, state TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL,
        kind TEXT NOT NULL, capture_id TEXT REFERENCES captures(id),
        state TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
        snapshot TEXT NOT NULL
    );
"""

# Version 2 adds browser inventory metadata. Raw bytes are never stored; a
# verification row describes one observed file identity and is deleted when
# that identity changes. Archive is a reversible flag, never a deletion.
_MIGRATE_V2 = """
    ALTER TABLE captures ADD COLUMN display_name TEXT;
    ALTER TABLE captures ADD COLUMN archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1));
    ALTER TABLE captures ADD COLUMN analysis_state TEXT;
    ALTER TABLE captures ADD COLUMN first_seen REAL;
    CREATE TABLE capture_verifications (
        capture_id TEXT PRIMARY KEY REFERENCES captures(id),
        status TEXT NOT NULL, reason TEXT, support TEXT NOT NULL,
        device INTEGER NOT NULL, inode INTEGER NOT NULL, size_bytes INTEGER NOT NULL,
        modified_unix_ns TEXT NOT NULL, sha256 TEXT, created_unix_ns TEXT,
        observed_duration_ns TEXT, session_uid TEXT, track_id INTEGER,
        track_length_m INTEGER, session_type INTEGER, session_mode TEXT,
        records INTEGER NOT NULL, payload_bytes INTEGER NOT NULL,
        verified_at REAL NOT NULL
    );
"""


BACKGROUND_BUSY = "A recording is being verified. Wait for it to finish or cancel it in Sessions."


class AppError(Exception):
    def __init__(self, message: str, status: int = 503):
        super().__init__(message)
        self.status = status


def safe_path(path: Path) -> None:
    """Managed paths must have no symlink components, including dangling links."""
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise AppError("The local data directory must not contain symbolic links.")


class FileLease:
    """A POSIX lock held by its owner, never a PID-based lock-file deletion."""

    def __init__(self, path: Path):
        safe_path(path)
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(self.fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise AppError("Invalid local operation lock.")
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            current = path.stat(follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise AppError("The local operation lock changed. Restart the app.")
        except BlockingIOError as error:
            os.close(self.fd)
            self.fd = -1
            raise AppError("Another local app or operation is already running.", 409) from error
        except BaseException:
            os.close(self.fd)
            self.fd = -1
            raise

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


class RecordingRuntime:
    """One app instance and at most one receiver/probe, with caller-owned close."""

    def __init__(self, data_root: str | Path = "data", *, udp_port: int = DEFAULT_PORT,
                 connection_timeout: float = 15.0):
        if type(udp_port) is not int or not 1 <= udp_port <= 65535:
            raise ValueError("UDP port must be between 1 and 65535")
        if not 0 < connection_timeout <= 15:
            raise ValueError("Connection timeout must be greater than zero and at most 15 seconds")
        self.root = Path(data_root).absolute()
        self.state_dir = self.root / "app"
        self.captures = self.root / "captures"
        for path in (self.root, self.state_dir, self.captures):
            safe_path(path)
            path.mkdir(parents=True, exist_ok=True)
        self._directories = {path: (path.stat().st_dev, path.stat().st_ino)
                             for path in (self.root, self.state_dir, self.captures)}
        self.database = self.state_dir / "app.sqlite3"
        self.library_database = self.root / "library" / "telemetry.sqlite3"
        self.operation_lock = self.state_dir / "operation.lock"
        self.udp_port = udp_port
        self.connection_timeout = connection_timeout
        self._mutex = threading.RLock()
        self._active = None
        self._last = None
        self._thread = None
        self._stop = None
        self._closing = False
        self._started = 0.0
        self._last_traffic = None
        self._packets_seen = 0
        # One background (non-recording) operation, e.g. capture verification.
        self._background = None
        self._background_stop = None
        self._background_thread = None
        self._background_started = 0.0
        self._background_last = None
        self._instance = FileLease(self.state_dir / "server.lock")
        try:
            # Recovery cannot claim old operations stopped while their lease is held.
            lease = FileLease(self.operation_lock)
            try:
                self._initialize()
            finally:
                lease.close()
        except BaseException:
            self._instance.close()
            raise

    def _check_directories(self):
        for path, identity in self._directories.items():
            safe_path(path)
            current = path.stat()
            if (current.st_dev, current.st_ino) != identity:
                raise AppError("The local data directory changed. Restart the app.")

    def _connect(self):
        self._check_directories()
        safe_path(self.database)
        connection = sqlite3.connect(self.database, timeout=1.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _initialize(self):
        with closing(self._connect()) as db, db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, APP_STATE_VERSION):
                raise AppError("Unsupported app-state version. Keep your data and use a compatible app.")
            if version < APP_STATE_VERSION:
                # One transaction: a failed migration leaves the previous version intact.
                db.executescript(f"BEGIN; {_SCHEMA_V1} {_MIGRATE_V2} "
                                 f"PRAGMA user_version={APP_STATE_VERSION}; COMMIT;")
            rows = db.execute("SELECT snapshot FROM jobs").fetchall()
            for row in rows:
                job = json.loads(row["snapshot"])
                if job["state"] not in TERMINAL:
                    job.update(state="interrupted", message="The app stopped before this operation completed. Original data was kept.")
                    self._write(db, job)

    @staticmethod
    def _write(db, job):
        db.execute("UPDATE jobs SET state=?, updated=?, snapshot=? WHERE id=?",
                   (job["state"], time.time(), json.dumps(job), job["id"]))
        # Only a recording owns its capture's recording state.
        if job["capture_id"] and job["kind"] == "record":
            db.execute("UPDATE captures SET state=? WHERE id=?", (job["state"], job["capture_id"]))

    def _load(self, *, job_id=None, request_id=None):
        with closing(self._connect()) as db:
            if job_id is not None:
                row = db.execute("SELECT snapshot FROM jobs WHERE id=?", (job_id,)).fetchone()
            elif request_id is not None:
                row = db.execute("SELECT snapshot FROM jobs WHERE request_id=?", (request_id,)).fetchone()
            else:
                # The shared status board reports recording work only.
                row = db.execute("SELECT snapshot FROM jobs WHERE kind IN (?, ?) "
                                 "ORDER BY updated DESC, id DESC LIMIT 1", RECORDING_KINDS).fetchone()
            return json.loads(row["snapshot"]) if row else None

    def status(self, job_id=None):
        with self._mutex:
            if job_id is not None and not ID.fullmatch(job_id):
                raise AppError("Invalid operation identifier.", 400)
            if job_id is not None:
                background = self._background
                if background is not None and background["id"] == job_id:
                    result = copy.deepcopy(background)
                    result["elapsed_seconds"] = round(time.monotonic() - self._background_started, 1)
                    return result
                if self._background_last is not None and self._background_last["id"] == job_id:
                    return copy.deepcopy(self._background_last)
            job = self._active if self._active and job_id in (None, self._active["id"]) else None
            if job is None:
                job = self._last if self._last and job_id in (None, self._last["id"]) else self._load(job_id=job_id)
            result = copy.deepcopy(job)
            if job is self._active and result is not None:
                result["elapsed_seconds"] = round(time.monotonic() - self._started, 1)
                result["receiving_stale"] = self._last_traffic is None or time.monotonic() - self._last_traffic > 3
            return result

    def start(self, kind: str, request_id: str):
        if kind not in ("probe", "record") or not isinstance(request_id, str) or not ID.fullmatch(request_id):
            raise AppError("Expected a valid operation type and request identifier.", 400)
        with self._mutex:
            if self._closing:
                raise AppError("The app is shutting down.", 409)
            previous = self._load(request_id=request_id)
            if previous:
                if previous["kind"] != kind:
                    raise AppError("That request identifier was already used for another operation.", 409)
                return self.status(previous["id"])
            if self._active is not None:
                raise AppError("Stop the current operation before starting another.", 409)
            if self._background is not None:
                raise AppError(BACKGROUND_BUSY, 409)
            lease = FileLease(self.operation_lock)
            job = None
            try:
                capture_id = uuid.uuid4().hex if kind == "record" else None
                job = dict(id=uuid.uuid4().hex, kind=kind, capture_id=capture_id,
                           filename=f"{capture_id}.f1cap" if capture_id else None,
                           state="waiting", message="Waiting for F1 25 Lap Data and Car Telemetry.",
                           udp_port=self.udp_port, created=time.time(), elapsed_seconds=0,
                           records_written=0, packets_received=0, payload_bytes=0,
                           receiving_stale=True)
                with closing(self._connect()) as db, db:
                    if capture_id:
                        db.execute("INSERT INTO captures (id, basename, state, first_seen) VALUES (?, ?, ?, ?)",
                                   (capture_id, job["filename"], "waiting", job["created"]))
                    db.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                               (job["id"], request_id, kind, capture_id, job["state"], job["created"],
                                job["created"], json.dumps(job)))
                self._active = job
                self._started = time.monotonic()
                self._last_traffic = None
                self._packets_seen = 0
                self._stop = threading.Event()
                self._thread = threading.Thread(target=self._run, args=(job, self._stop, lease),
                                                name="telemetry-receiver", daemon=False)
                self._thread.start()
                return self.status(job["id"])
            except BaseException as error:
                if job is not None and self._active is job:
                    self._finish(job, "error", "The receiver could not start. Retry the operation.")
                    self._active = None
                    self._thread = None
                    self._stop = None
                lease.close()
                if isinstance(error, RuntimeError):
                    raise AppError("The receiver could not start. Retry the operation.") from error
                raise

    def stop(self, job_id):
        with self._mutex:
            job = self.status(job_id)
            if job is None:
                raise AppError("Operation not found.", 404)
            background = self._background
            if background is not None and background["id"] == job_id:
                if background["state"] not in TERMINAL and background["state"] != "stopping":
                    background.update(state="stopping", stage="Cancelling",
                                      message="Cancelling; nothing from this run will be saved.")
                    self._background_stop.set()
                return self.status(job_id)
            if self._active and self._active["id"] == job_id:
                self._active.update(state="stopping", message="Stopping safely; waiting for the recording to close.")
                self._stop.set()
            return self.status(job_id)

    def _progress(self, job, stats, *, state="waiting", records=0):
        with self._mutex:
            packets = sum(stats.packet_counts.values()) + stats.malformed_datagrams
            if packets > self._packets_seen:
                self._last_traffic = time.monotonic()
            self._packets_seen = packets
            # A receiver's saved callback precedes the registry transaction.
            if job["state"] != "stopping":
                job["state"] = "stopping" if state == "saved" else state
            job.update(records_written=records, packets_received=packets, payload_bytes=stats.total_bytes)
            if job["state"] == "recording":
                job["message"] = "Recording. You can stop safely even when telemetry is silent."

    def _finish(self, job, state, message):
        final = {**job, "state": state, "message": message,
                 "elapsed_seconds": round(time.monotonic() - self._started, 1)}
        try:
            with closing(self._connect()) as db, db:
                self._write(db, final)
        except (OSError, sqlite3.Error, AppError):
            final.update(state="error", message="The receiver closed, but its status could not be saved. Original recording data was kept. Restart the app to recover its status.")
        self._last = final

    def _run(self, job, stop, lease):
        state, message = "error", "The receiver failed. Original recording data was kept."
        try:
            self._check_directories()
            if job["kind"] == "record":
                def progress(snapshot):
                    self._progress(job, snapshot.stats, state=snapshot.state, records=snapshot.records_written)
                result = record_capture(self.captures / job["filename"], stop_event=stop,
                                        on_status=progress, port=self.udp_port,
                                        connection_timeout=self.connection_timeout)
                state = result.status
                message = {"saved": "Recording saved safely.", "cancelled": "Cancelled before recording; no capture was created.",
                           "timed_out": "Connection timed out. Check UDP Telemetry, the Mac IP address and the game's UDP port.",
                           "buffer_full": "Too much data arrived before connection verification. No capture was created."}[state]
            else:
                with bind_udp_socket("0.0.0.0", self.udp_port) as udp:
                    result = check_connection(udp, timeout=self.connection_timeout, stop_event=stop,
                                              on_progress=lambda stats, remaining: self._progress(job, stats))
                self._progress(job, result.stats)
                state = "completed" if result.connected else "cancelled" if result.status == "interrupted" else result.status
                message = {"completed": "Connection check passed. No recording was created. This is the last check result, not a live connection monitor.",
                           "cancelled": "Connection check cancelled; no recording was created.",
                           "timed_out": "Connection timed out. Check UDP Telemetry, the Mac IP address and the game's UDP port."}[state]
            self._check_directories()
        except CaptureServiceError as error:
            message = "Could not listen on the UDP port. Close other telemetry receivers and retry." if error.code == "bind_failed" else "Could not write or close the recording. Check disk space and permissions. Original data was kept."
            state = "error"
        except (OSError, sqlite3.Error, AppError, ValueError) as error:
            state = "error"
            message = "The receiver could not use its port or local storage. Check other receivers, disk space and permissions, then retry."
        except BaseException:
            # A process-control interruption never becomes a saved recording.
            state = "interrupted"
            message = "The receiver was interrupted. Original recording data was kept."
        finally:
            with self._mutex:
                self._finish(job, state, message)
                lease.close()
                self._active = None
                self._stop = None
                self._thread = None

    def start_background(self, kind, request_id, capture_id, fields, work):
        """Run one non-recording operation holding the app-wide operation lease.

        ``work(job, stop, update)`` runs on a worker thread and returns
        ``(state, message, persist)``. ``persist(db)``, when given, is committed
        in the same transaction as the final job state, and only if no cancel
        was accepted first: cancellation never stores partial results.
        """
        if kind in RECORDING_KINDS or not isinstance(request_id, str) or not ID.fullmatch(request_id):
            raise AppError("Expected a valid request identifier.", 400)
        with self._mutex:
            if self._closing:
                raise AppError("The app is shutting down.", 409)
            previous = self._load(request_id=request_id)
            if previous:
                if previous["kind"] != kind or previous["capture_id"] != capture_id:
                    raise AppError("That request identifier was already used for another operation.", 409)
                return self.status(previous["id"])
            if self._active is not None:
                raise AppError("Stop the current recording or connection check first.", 409)
            if self._background is not None:
                raise AppError(BACKGROUND_BUSY, 409)
            lease = FileLease(self.operation_lock)
            try:
                job = dict(id=uuid.uuid4().hex, kind=kind, capture_id=capture_id, created=time.time(),
                           elapsed_seconds=0, **fields)
                with closing(self._connect()) as db, db:
                    db.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                               (job["id"], request_id, kind, capture_id, job["state"], job["created"],
                                job["created"], json.dumps(job)))
                stop = threading.Event()
                thread = threading.Thread(target=self._run_background, args=(job, stop, lease, work),
                                          name=f"app-{kind}", daemon=False)
                self._background, self._background_stop = job, stop
                self._background_started = time.monotonic()
                self._background_thread = thread
                thread.start()
                return self.status(job["id"])
            except BaseException:
                if self._background is not None and self._background_thread is not None \
                        and not self._background_thread.is_alive():
                    self._background = self._background_stop = self._background_thread = None
                lease.close()
                raise

    def _update_background(self, job, **values):
        with self._mutex:
            if self._background is job:
                job.update(values)

    def _run_background(self, job, stop, lease, work):
        state, message, persist = "error", "The operation failed. Original recordings were kept.", None
        try:
            state, message, persist = work(job, stop, lambda **values: self._update_background(job, **values))
        except Exception:
            state, message, persist = "error", "The operation failed. Original recordings were kept.", None
        except BaseException:
            state, message, persist = "interrupted", "The operation was interrupted. Nothing was saved.", None
        finally:
            with self._mutex:
                if stop.is_set() and state not in ("error", "interrupted"):
                    # A cancel accepted before this point always wins over publication.
                    state, message, persist = "cancelled", "Cancelled. Nothing from this run was saved.", None
                final = {**job, "state": state, "message": message, "stage": None,
                         "elapsed_seconds": round(time.monotonic() - self._background_started, 1)}
                try:
                    with closing(self._connect()) as db, db:
                        if persist is not None:
                            persist(db)
                        self._write(db, final)
                except (OSError, sqlite3.Error, AppError):
                    final.update(state="error", message="The result could not be saved. Original recordings were kept. Retry the operation.")
                self._background_last = final
                self._background = self._background_stop = self._background_thread = None
                lease.close()

    def background_status(self):
        """The running non-recording operation, if any, with elapsed time."""
        with self._mutex:
            return self.status(self._background["id"]) if self._background is not None else None

    def close(self):
        with self._mutex:
            self._closing = True
            threads = [self._thread, self._background_thread]
            for event in (self._stop, self._background_stop):
                if event:
                    event.set()
        for thread in threads:
            if thread is not None:
                thread.join()
        self._instance.close()
