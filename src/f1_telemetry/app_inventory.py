"""Browser inventory of managed raw captures: registry, verification and organization.

Cheap enumeration (``discover_captures``) runs on every listing and never reads
file contents. Full verification (``inspect_capture``) runs only as a background
operation holding the app-wide operation lease. Display names and archive flags
live in the app-state database; raw files are never renamed, moved or deleted.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import time
import unicodedata
import uuid
from contextlib import closing
from functools import lru_cache
from urllib.parse import quote

from f1_telemetry.app_analysis import rejection
from f1_telemetry.app_runtime import ID, AppError, RecordingRuntime
from f1_telemetry.capture_inventory import InventoryPathError, discover_captures, inspect_capture
from f1_telemetry.corner_catalog import load_bundled_corner_catalog
from f1_telemetry.library_service import _SESSION_TABLES, _where


MAX_NAME = 120
# Packet/session evidence that makes a raw-valid capture unusable as one session.
INVALID_SUPPORT = {
    "multiple_sessions": "More than one session recorded",
    "conflicting_session_metadata": "Conflicting session metadata",
    "invalid_session_metadata": "Invalid session metadata",
    "invalid_packet_evidence": "Malformed packet evidence",
    "unsupported_packet_contract": "Unsupported game or packet version",
}
INVALID_REASONS = {
    "truncated_capture": "Truncated file",
    "invalid_framing_or_checksum": "Corrupt framing or checksum (CRC)",
    "unsupported_capture_version": "Unsupported capture format",
}
SESSION_LABELS = {"time_trial": "Time Trial", "unsupported_session_mode": "Unsupported mode",
                  "multiple_sessions": "Multiple sessions"}
# Why a recording that is not a single verified Time Trial can't be analysed.
NOT_ANALYSABLE = {"unsupported_session_mode": "Only Time Trial can be analysed",
                  "unknown": "No session information"}
# Why the Recordings folder can't be listed (the same folder Settings reports as unreadable).
CAPTURES_UNREADABLE = ("The Recordings folder (captures/) can’t be read. Check this folder’s permissions, "
                       "then try again.")
CAPTURES_UNAVAILABLE = ("The Recordings folder (captures/) can’t be read. Check that it exists and its disk "
                        "is available, then try again.")
# Persisted analysis outcomes shown when no library result exists.
ANALYSIS_OUTCOMES = ("failed", "no_laps", "interrupted")


@lru_cache(maxsize=1)
def _track_names() -> dict[tuple[int, int], str]:
    try:
        catalog = load_bundled_corner_catalog()
    except (OSError, ValueError):
        return {}
    return {(track.track_id, track.track_length_m): track.display_name for track in catalog.tracks}


def track_label(track_id, length):
    if track_id is None:
        return None
    return _track_names().get((track_id, length)) or f"Track {track_id}"


def _identity(info: os.stat_result) -> tuple[int, int, int, str]:
    return info.st_dev, info.st_ino, info.st_size, str(info.st_mtime_ns)


def clean_name(value) -> str | None:
    """A display title, or None to fall back to the file name. Never a path."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise AppError("A display name must be text.", 400)
    value = " ".join(value.split())
    if any(unicodedata.category(character).startswith("C") for character in value):
        raise AppError("A display name cannot contain control characters.", 400)
    if len(value) > MAX_NAME:
        raise AppError(f"A display name can have at most {MAX_NAME} characters.", 400)
    return value or None


def _result_laps(db, bundle_ids) -> dict[str, tuple[int, list[int]]]:
    """Stored reference and compared laps per result; results without one reference are left out."""
    if not bundle_ids:
        return {}
    marks = ",".join("?" * len(bundle_ids))
    pairs = {}
    for bundle_id, reference, compared in db.execute(
            f"SELECT bundle_id, reference_lap, comparison_lap FROM comparisons WHERE bundle_id IN ({marks}) "
            "ORDER BY bundle_id, comparison_lap", tuple(bundle_ids)):
        pairs.setdefault(bundle_id, []).append((reference, compared))
    return {bundle_id: (rows[0][0], [lap for _, lap in rows]) for bundle_id, rows in pairs.items()
            if len({reference for reference, _ in rows}) == 1}


def result_label(reference, compared) -> str | None:
    """A short label telling results of one recording apart, e.g. "Reference lap 3 · laps 1, 6"."""
    if reference is None or not compared:
        return None
    return f"Reference lap {reference} · {'lap' if len(compared) == 1 else 'laps'} {', '.join(map(str, compared))}"


def _read_library(database):
    return closing(sqlite3.connect(f"file:{quote(str(database))}?mode=ro", uri=True, timeout=1.0))


def result_labels(database, bundle_ids) -> dict[str, str]:
    """Labels for analysed-session rows, read-only from the library index; empty if it is unreadable."""
    try:
        with _read_library(database) as db:
            laps = _result_laps(db, list(bundle_ids))
    except sqlite3.Error:
        return {}
    return {bundle_id: result_label(*value) for bundle_id, value in laps.items()}


def analysed_recordings(database, filters) -> int | None:
    """How many distinct recordings the filtered analysis results come from; None if unreadable."""
    where, values = _where(filters)
    try:
        with _read_library(database) as db:
            return db.execute(f"SELECT count(DISTINCT c.sha256) {_SESSION_TABLES} {where}", values).fetchone()[0]
    except sqlite3.Error:
        return None


class CaptureInventory:
    """Registry and background verification over the runtime's fixed capture root."""

    def __init__(self, runtime: RecordingRuntime):
        self.runtime = runtime

    # -- enumeration -------------------------------------------------------

    def _excluded(self) -> frozenset[str]:
        with self.runtime._mutex:
            active = self.runtime._active
            if active is not None and active["kind"] == "record" and active.get("filename"):
                return frozenset({active["filename"]})
        return frozenset()

    def _bundles(self, digests):
        """Known analysis results per capture SHA-256, read-only from the library index."""
        if not digests:
            return {}
        try:
            with _read_library(self.runtime.library_database) as db:
                marks = ",".join("?" * len(digests))
                rows = db.execute(
                    f"SELECT capture_sha256, bundle_id, algorithm_version FROM bundles "
                    f"WHERE capture_sha256 IN ({marks}) ORDER BY algorithm_version DESC, bundle_id",
                    tuple(digests)).fetchall()
                laps = _result_laps(db, [bundle_id for _, bundle_id, _ in rows])
        except sqlite3.Error:
            return None
        found = {}
        for digest, bundle_id, algorithm in rows:
            reference, compared = laps.get(bundle_id, (None, []))
            found.setdefault(digest, []).append({
                "bundle_id": bundle_id, "algorithm_version": algorithm, "reference_lap": reference,
                "comparison_laps": compared, "label": result_label(reference, compared)})
        return found

    def list(self):
        """Enumerate, register new files, invalidate changed identities, and describe each."""
        excluded = self._excluded()
        try:
            candidates = discover_captures(self.runtime.captures, excluded_basenames=excluded)
        except InventoryPathError as error:
            raise AppError("The recordings folder is not a safe local directory.", 503) from error
        except PermissionError as error:
            raise AppError(CAPTURES_UNREADABLE, 503) from error
        except OSError as error:
            raise AppError(CAPTURES_UNAVAILABLE, 503) from error
        present = {item.basename: item for item in candidates}
        now = time.time()
        with closing(self.runtime._connect()) as db, db:
            known = {row["basename"] for row in db.execute("SELECT basename FROM captures")}
            for name in present.keys() - known:
                # Another listing (a second tab, status polling) may have registered the same file
                # since the read above. Its row wins and keeps its ID; the rows are re-read below.
                db.execute("INSERT INTO captures (id, basename, state, first_seen) VALUES (?, ?, 'discovered', ?) "
                           "ON CONFLICT(basename) DO NOTHING", (uuid.uuid4().hex, name, now))
            rows = db.execute("""
                SELECT c.id, c.basename, c.state, c.display_name, c.archived, c.analysis_state, c.first_seen,
                       v.status, v.reason, v.support, v.device, v.inode, v.size_bytes, v.modified_unix_ns,
                       v.sha256, v.created_unix_ns, v.observed_duration_ns, v.track_id, v.track_length_m,
                       v.session_mode, v.records, v.verified_at
                FROM captures c LEFT JOIN capture_verifications v ON v.capture_id = c.id
                ORDER BY c.basename""").fetchall()
            rows = [dict(row) for row in rows]
            for row in rows:
                candidate = present.get(row["basename"])
                if candidate is None or row["status"] is None:
                    continue
                try:
                    info = os.stat(self.runtime.captures / row["basename"], follow_symlinks=False)
                    identity = _identity(info)
                except OSError:
                    identity = None
                stored = (row["device"], row["inode"], row["size_bytes"], row["modified_unix_ns"])
                if identity != stored or (candidate.size_bytes, candidate.modified_unix_ns) != stored[2:]:
                    # The verified bytes are no longer proven to be the bytes on disk.
                    db.execute("DELETE FROM capture_verifications WHERE capture_id=?", (row["id"],))
                    for key in ("status", "reason", "support", "sha256", "created_unix_ns",
                                "observed_duration_ns", "track_id", "track_length_m", "session_mode",
                                "records", "verified_at"):
                        row[key] = None
                    row["changed"] = True
        job = self.runtime.background_status()
        verifying = job["capture_id"] if job and job["kind"] == "verify" else None
        analysing = job["capture_id"] if job and job["kind"] == "analyze" else None
        recording = {name for name in excluded}
        bundles = self._bundles({row["sha256"] for row in rows if row["sha256"]})
        items = []
        for row in rows:
            name = row["basename"]
            if name not in present and name not in recording:
                continue  # Registry rows without a file (cancelled or not yet created) stay hidden.
            items.append(self._describe(row, present.get(name), name in recording,
                                        row["id"] == verifying, bundles, row["id"] == analysing))
        return {"captures": items, "job": job, "recovering": self.runtime.recovering,
                "library_available": bundles is not None}

    @staticmethod
    def _describe(row, candidate, recording, verifying, bundles, analysing=False):
        status, support = row["status"], row["support"]
        problem = None
        if recording:
            integrity = "recording"
        elif verifying:
            integrity = "verifying"
        elif status in ("invalid", "unsupported"):
            integrity, problem = "invalid", INVALID_REASONS.get(row["reason"], "Invalid capture")
        elif status == "verified" and support in INVALID_SUPPORT:
            integrity, problem = "invalid", INVALID_SUPPORT[support]
        elif status == "verified":
            integrity = "verified"
        elif row["state"] == "interrupted":
            integrity = "interrupted"
        else:
            integrity = "unverified"
        results = []
        analysis = analysis_note = None
        if status == "verified" and support not in INVALID_SUPPORT:
            # Existing library results stay linked whatever produced them.
            results = (bundles or {}).get(row["sha256"], [])
            if analysing:
                analysis = "analysing"
            elif results:
                analysis = "ready"
            elif support != "time_trial":
                analysis, analysis_note = "unsupported", NOT_ANALYSABLE.get(support, "Not a Time Trial session")
            elif (refused := rejection(row["analysis_state"], row["sha256"])) is not None:
                # A lasting engine refusal of these verified bytes: its reason, no retry.
                analysis, analysis_note = refused.outcome, refused.note
            elif row["analysis_state"] in ANALYSIS_OUTCOMES:
                analysis = row["analysis_state"]
            elif bundles is not None:
                analysis = "unanalysed"
        verified = status == "verified"
        # One verified Time Trial session, unchanged since verification, with no result yet.
        can_analyse = (analysis in ("unanalysed", "failed", "interrupted")
                       and not recording and not verifying and not row.get("changed"))
        return {
            "id": row["id"], "basename": row["basename"], "display_name": row["display_name"],
            "archived": bool(row["archived"]), "integrity": integrity, "problem": problem,
            "analysis": analysis, "analysis_note": analysis_note, "results": results,
            "can_analyse": can_analyse,
            "recording_interrupted": row["state"] == "interrupted",
            "changed_since_verification": bool(row.get("changed")),
            "size_bytes": candidate.size_bytes if candidate else None,
            # Known only from a fully verified scan; never guessed from names or stat.
            "created_unix_ns": row["created_unix_ns"] if verified else None,
            "observed_duration_ns": row["observed_duration_ns"] if verified else None,
            "track": track_label(row["track_id"], row["track_length_m"]) if verified else None,
            # Unknown, conflicting or malformed session evidence stays Unknown.
            "session": SESSION_LABELS.get(support) if verified else None,
            "records": row["records"] if verified else None,
            "verified_at": row["verified_at"],
            # When this app first listed the file: orders recordings that have no verified time yet.
            "first_seen": row.get("first_seen"),
            "can_verify": not recording and not verifying and not analysing,
        }

    # -- organization ------------------------------------------------------

    def _capture(self, db, capture_id):
        if not isinstance(capture_id, str) or not ID.fullmatch(capture_id):
            raise AppError("Invalid recording identifier.", 400)
        row = db.execute("SELECT id, basename FROM captures WHERE id=?", (capture_id,)).fetchone()
        if row is None:
            raise AppError("Recording not found.", 404)
        return row

    def rename(self, capture_id, display_name):
        name = clean_name(display_name)
        with closing(self.runtime._connect()) as db, db:
            self._capture(db, capture_id)
            db.execute("UPDATE captures SET display_name=? WHERE id=?", (name, capture_id))
        return {"id": capture_id, "display_name": name}

    def set_archived(self, capture_id, archived):
        if type(archived) is not bool:
            raise AppError("Archived must be true or false.", 400)
        with closing(self.runtime._connect()) as db, db:
            self._capture(db, capture_id)
            db.execute("UPDATE captures SET archived=? WHERE id=?", (int(archived), capture_id))
        return {"id": capture_id, "archived": archived}

    # -- verification ------------------------------------------------------

    def verify(self, capture_id, request_id):
        with closing(self.runtime._connect()) as db:
            basename = self._capture(db, capture_id)["basename"]
        # A retried request returns its original operation before any other check.
        previous = self.runtime._load(request_id=request_id) if isinstance(request_id, str) and ID.fullmatch(request_id) else None
        if previous is None:
            if basename in self._excluded():
                raise AppError("This recording is still being written. Stop it before verifying.", 409)
            if not (self.runtime.captures / basename).is_file():
                raise AppError("The recording file is missing.", 404)
        fields = dict(state="verifying", stage="Checking records and checksums", basename=basename,
                      message="Verifying. You can leave this page; verification keeps running.",
                      records_read=0, bytes_read=0, source_size_bytes=None, outcome=None)
        return self.runtime.start_background(
            "verify", request_id, capture_id, fields,
            lambda job, stop, update: self._verify(capture_id, basename, stop, update))

    def _verify(self, capture_id, basename, stop, update):
        root = self.runtime.captures
        path = root / basename
        try:
            self.runtime._check_directories()
            before = os.stat(path, follow_symlinks=False)
            if not stat.S_ISREG(before.st_mode):
                raise InventoryPathError("not a regular file")
            result = inspect_capture(
                root, basename, excluded_basenames=self._excluded(), stop_event=stop,
                on_progress=lambda value: update(records_read=value.records_read, bytes_read=value.bytes_read,
                                                 source_size_bytes=value.source_size_bytes))
            after = os.stat(path, follow_symlinks=False)
        except InventoryPathError:
            return "error", "This recording can't be checked safely (unsafe name or link). Nothing was saved.", None
        except FileNotFoundError:
            return "error", "The recording file is missing. Nothing was saved.", None
        except (OSError, AppError):
            return "error", "The recording could not be read. Check permissions and retry.", None
        update(records_read=result.records_read)
        if result.status == "cancelled":
            return "cancelled", "Cancelled. Nothing from this run was saved.", None
        if result.status == "changed" or _identity(before) != _identity(after):
            return "error", "The file changed while it was checked. Nothing was saved; verify again.", None
        update(outcome=result.status)
        identity = _identity(before)
        verified = result.status == "verified"

        def persist(db):
            db.execute("""INSERT OR REPLACE INTO capture_verifications VALUES
                          (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                       (capture_id, result.status, result.reason, result.support, *identity,
                        result.source_sha256 if verified else None, result.created_unix_ns if verified else None,
                        result.observed_duration_ns if verified else None, result.session_uid if verified else None,
                        result.track_id if verified else None, result.track_length_m if verified else None,
                        result.session_type if verified else None, result.session_mode if verified else None,
                        result.records_read, result.payload_bytes, time.time()))

        if verified and result.support in INVALID_SUPPORT:
            message = f"Checked: raw data is intact, but {INVALID_SUPPORT[result.support].lower()}."
        elif verified:
            message = "Verified: every record and checksum is intact."
        else:
            message = f"Checked: {INVALID_REASONS.get(result.reason, 'invalid capture').lower()}. The file was not changed."
        return "completed", message, persist


__all__ = ["CaptureInventory", "analysed_recordings", "clean_name", "result_label", "result_labels",
           "track_label"]
