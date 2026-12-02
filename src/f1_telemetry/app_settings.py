"""Settings page: UDP port, Xbox connection help, storage summary and index rebuild.

Nothing here accepts a path from HTTP. Storage and rebuild work only on the
runtime's fixed managed directories (plus, for the rebuild, result folders the
previous index already referenced). The rebuild runs as the single background
operation under the app-wide operation lease and replaces the session index
only after a complete, verified build; failure or cancel keeps the old index.
"""

from __future__ import annotations

import ipaddress
import os
import shutil
import socket
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path

from flask import render_template

from f1_telemetry.app_runtime import ID, TERMINAL, AppError, safe_path
from f1_telemetry.probe import DEFAULT_PORT

KIND = "rebuild_index"
REBUILD_PREFIX = ".library-app-rebuild-"
# RFC 5737 documentation address. Connecting a UDP socket only asks the kernel
# for a route; no datagram is sent and no external host is contacted.
_ROUTE_PROBE = ("192.0.2.1", 9)


# -- LAN address -------------------------------------------------------------

def lan_address() -> str | None:
    """This Mac's private IPv4 address on its default route, or None if unknown."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(_ROUTE_PROBE)
            address = probe.getsockname()[0]
    except OSError:
        return None
    try:
        value = ipaddress.IPv4Address(address)
    except ValueError:
        return None
    if not value.is_private or value.is_loopback or value.is_link_local or value.is_unspecified:
        return None
    return address


# -- Storage summary -----------------------------------------------------------

def _walk(root: Path):
    """(regular files, bytes, top-level entries, complete) without following links."""
    files = size = 0
    top = []
    complete = True
    pending = [(root, True)]
    while pending:
        directory, is_top = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        complete = False
                        continue
                    if is_top:
                        top.append((entry.name, info.st_mode))
                    if stat.S_ISREG(info.st_mode):
                        files += 1
                        size += info.st_size
                    elif stat.S_ISDIR(info.st_mode):
                        pending.append((Path(entry.path), False))
        except OSError:
            if is_top:
                raise
            complete = False
    return files, size, top, complete


def _summary(key, label, folder, path, count_label):
    item = dict(key=key, label=label, folder=folder, state="ok", items=0, item_label=count_label,
                files=0, size_bytes=0)
    try:
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        item["state"] = "empty"
        return item
    except OSError:
        item["state"] = "unreadable"
        return item
    if not stat.S_ISDIR(info.st_mode):
        item["state"] = "unreadable"
        return item
    try:
        files, size, top, complete = _walk(path)
    except OSError:
        item["state"] = "unreadable"
        return item
    item.update(files=files, size_bytes=size, state="ok" if complete else "incomplete")
    visible = [(name, mode) for name, mode in top if not name.startswith(".")]
    if key == "recordings":
        item["items"] = sum(1 for name, mode in visible if stat.S_ISREG(mode) and name.endswith(".f1cap"))
    elif key == "results":
        item["items"] = sum(1 for name, mode in visible if stat.S_ISDIR(mode))
    else:
        item["items"] = files
    if not files and item["state"] == "ok":
        item["state"] = "empty"
    return item


def storage(runtime) -> list[dict]:
    """Counts and sizes of the fixed managed folders; read-only, no path input."""
    from f1_telemetry.app_analysis import BUNDLE_DIRECTORY

    root = runtime.root
    return [
        _summary("recordings", "Recordings", "captures", runtime.captures, "recordings"),
        _summary("results", "Analysis results", BUNDLE_DIRECTORY, root / BUNDLE_DIRECTORY, "results"),
        _summary("index", "Session index", runtime.library_database.parent.name,
                 runtime.library_database.parent, "files"),
        _summary("state", "App state", runtime.state_dir.name, runtime.state_dir, "files"),
    ]


# -- Index rebuild -------------------------------------------------------------

def _bundle_roots(root: Path) -> list[Path]:
    """Folders holding an analysis result under a real managed directory."""
    found = []
    pending = [root]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            names = {}
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                names[entry.name] = entry.stat(follow_symlinks=False).st_mode
        if any(stat.S_ISREG(names.get(name, 0)) for name in ("analysis.json", "bundle.json")):
            found.append(directory)
        pending.extend(directory / name for name, mode in names.items() if stat.S_ISDIR(mode))
    return sorted(found)


class IndexRebuild:
    """Verified rebuild of the session index as the app's one background job."""

    def __init__(self, runtime):
        self.runtime = runtime

    def start(self, request_id):
        if not isinstance(request_id, str) or not ID.fullmatch(request_id):
            raise AppError("Expected a valid request identifier.", 400)
        fields = dict(state="rebuilding", stage="Finding saved results", basename="the session index",
                      message="Rebuilding the session index. You can leave this page; it keeps running.",
                      results_total=None, results_checked=0, outcome=None)
        return self.runtime.start_background(KIND, request_id, None, fields, self._run)

    def latest(self):
        """The running rebuild, or the most recent one recorded in app state."""
        job = self.runtime.background_status()
        if job is not None and job["kind"] == KIND:
            return job
        with closing(self.runtime._connect()) as db:
            row = db.execute("SELECT id FROM jobs WHERE kind=? ORDER BY created DESC, id DESC LIMIT 1",
                             (KIND,)).fetchone()
        return self.runtime.status(row["id"]) if row else None

    def _run(self, job, stop, update):
        from f1_telemetry import library
        from f1_telemetry.app_analysis import bundle_root

        runtime = self.runtime
        database = Path(runtime.library_database)
        cancelled = ("cancelled", "Cancelled. The previous session index was kept.", None)
        failed_storage = ("failed", "The index could not be rebuilt because local storage could not be read "
                          "or written. Check permissions and disk space. The previous session index was kept.", None)
        try:
            runtime._check_directories()
            results = bundle_root(runtime)
            safe_path(results)
            safe_path(database)
            managed = _bundle_roots(results) if results.is_dir() else []
            if results.exists() and not results.is_dir():
                raise AppError("The analysis results folder is not usable.")
        except (OSError, AppError):
            return failed_storage

        try:
            # The folder list is read under the writer lock, as the CLI rebuild does,
            # so an import that finishes before the lock is taken is included.
            with library._writer_lock(database):
                old_roots, experiments, old_readable = self._previous(library, database)
                seen = {path.resolve() for path in managed}
                extra, dropped = [], 0
                for path in old_roots:
                    if path.resolve() in seen:
                        continue
                    seen.add(path.resolve())
                    if os.path.lexists(path):
                        extra.append(path)
                    else:
                        dropped += 1  # Previously indexed result whose folder no longer exists.
                roots = managed + extra
                update(stage="Verifying and indexing results", results_total=len(roots), results_checked=0)
                if stop.is_set():
                    return cancelled
                self._clean_leftovers(database.parent)
                with tempfile.TemporaryDirectory(prefix=REBUILD_PREFIX, dir=database.parent) as scratch:
                    staged = Path(scratch) / "library.sqlite3"
                    library._initialize(staged)
                    imported = 0
                    for number, root in enumerate(roots, 1):
                        if stop.is_set():
                            return cancelled
                        try:
                            imported += library._import_bundles(staged, [root])[0]
                        except ValueError as error:  # BundleError and LibraryError
                            return ("failed", f"Rebuild stopped: result {number} of {len(roots)}, "
                                    f"“{_label(root, results)}”, failed verification ({_reason(error)}). "
                                    "Every result must pass, so nothing was changed and the previous session "
                                    "index was kept. Check that result folder, then rebuild again.", None)
                        update(results_checked=number)
                    if experiments:
                        update(stage="Keeping setup experiments")
                        with closing(library.open_database(staged, read_only=False)) as connection, connection:
                            connection.execute("BEGIN IMMEDIATE")
                            for experiment_id, experiment_root, report_sha in experiments:
                                artifact = library.read_experiment_artifact(experiment_root, experiment_id, report_sha)
                                library.index_experiment(connection, Path(experiment_root), experiment_id,
                                                         report_sha, artifact)
                    if stop.is_set():
                        return cancelled
                    update(stage="Checking the new index")
                    library.verify_library(staged)
                    if not runtime.begin_finishing(job, stop, stage="Replacing the index"):
                        return cancelled
                    self._replace(staged, database)
        except ValueError as error:
            return ("failed", f"The new index did not pass verification ({_reason(error)}). "
                    "The previous session index was kept.", None)
        except (OSError, sqlite3.Error, AppError):
            return failed_storage

        notes = []
        if dropped:
            notes.append(f"{dropped} previously indexed result{'s' if dropped != 1 else ''} no longer on disk "
                         f"{'were' if dropped != 1 else 'was'} removed from the index.")
        if not old_readable:
            notes.append("The previous index could not be read, so only results in the app's analysis folder "
                         "were indexed.")
        if roots:
            summary = (f"Session index rebuilt: {len(roots)} saved result{'s' if len(roots) != 1 else ''} "
                       f"verified, {imported} indexed.")
        else:
            summary = "Session index rebuilt. No saved analysis results were found, so the index is empty."
        update(outcome=dict(results=len(roots), indexed=imported, dropped=dropped))
        return "completed", " ".join([summary, *notes]), None

    @staticmethod
    def _previous(library, database: Path):
        """Folders and setup experiments of the current index; callers hold the writer lock."""
        if not database.exists():
            return [], (), True
        try:
            with closing(library._open_database(database, read_only=True, allow_previous=True)) as old:
                roots = [Path(row[0]) for row in old.execute("SELECT root FROM bundles ORDER BY root")]
                experiments = (library.experiment_references(old)
                               if library._check_version(old, allow_previous=True) >= 4 else ())
            return roots, experiments, True
        except (sqlite3.Error, library.LibraryError, OSError):
            return [], (), False

    @staticmethod
    def _clean_leftovers(directory: Path):
        # Callers hold the operation lease and the library writer lock, so any
        # scratch folder with our prefix belongs to an interrupted earlier rebuild.
        for entry in os.scandir(directory):
            if entry.name.startswith(REBUILD_PREFIX) and entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path, ignore_errors=True)

    @staticmethod
    def _replace(staged: Path, database: Path):
        from f1_telemetry import library

        journals = [database.with_name(database.name + suffix) for suffix in ("-journal", "-wal")]
        if database.exists():
            try:
                old = library._open_database(database, read_only=False, allow_previous=True)
            except (sqlite3.Error, library.LibraryError):
                old = None
            if old is None:
                # A damaged index: a leftover journal could be replayed into the new file.
                if any(os.path.lexists(path) for path in journals):
                    raise AppError("The previous index has an unfinished write and was left unchanged.")
                os.replace(staged, database)
            else:
                with closing(old):
                    # Taking the write lock first settles any interrupted transaction.
                    old.execute("BEGIN IMMEDIATE")
                    os.replace(staged, database)
        else:
            os.link(staged, database)
        directory = os.open(database.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def _label(root: Path, results: Path) -> str:
    """A result's folder name for the summary: relative inside the app's folder, else its own name."""
    try:
        return f"{results.name}/{root.relative_to(results)}"
    except ValueError:
        return root.name


def _reason(error) -> str:
    text = str(error).strip().rstrip(".")
    # Engine reasons may name local folders; the browser only needs the cause.
    return text.split(":", 1)[0] if text else "unknown reason"


# -- HTTP ----------------------------------------------------------------------

def settings_snapshot(runtime, rebuild: IndexRebuild) -> dict:
    return dict(
        udp_port=runtime.udp_port, default_udp_port=DEFAULT_PORT,
        udp_port_override=runtime.udp_port_override, settings_warning=runtime.settings_warning,
        lan_address=lan_address(), storage=storage(runtime), rebuild=rebuild.latest(),
    )


def format_bytes(value) -> str:
    """Decimal units, matching the browser's status formatter."""
    amount, unit = max(0, int(value or 0)), 0
    units = ("B", "KB", "MB", "GB", "TB")
    scaled = float(amount)
    while scaled >= 1000 and unit < len(units) - 1:
        scaled /= 1000
        unit += 1
    return f"{scaled:.{2 if scaled < 10 else 1}f} {units[unit]}" if unit else f"{amount} B"


def register_settings(app, runtime, *, token, run, body, response):
    """Add the Settings page and its /api/app/v1 endpoints to the local app."""
    rebuild = IndexRebuild(runtime)
    app.extensions["index_rebuild"] = rebuild
    app.jinja_env.filters["filesize"] = format_bytes

    def page():
        try:
            snapshot = settings_snapshot(runtime, rebuild)
        except (AppError, sqlite3.Error, OSError):
            snapshot = None
        return render_template("settings.html", csrf_token=token, settings=snapshot,
                               data_root=str(runtime.root))

    def read():
        return run(lambda: response(settings_snapshot(runtime, rebuild)))

    def save_port():
        return run(lambda: response({"udp_port": runtime.set_udp_port(body({"udp_port"})["udp_port"])}))

    def start_rebuild():
        def create():
            job = rebuild.start(body({"request_id"})["request_id"])
            return response({"job": job}, 200 if job["state"] in TERMINAL else 202)
        return run(create)

    app.add_url_rule("/settings", "settings_page", page, methods=["GET"])
    app.add_url_rule("/api/app/v1/settings", "app_settings", read, methods=["GET"])
    app.add_url_rule("/api/app/v1/settings/udp-port", "app_settings_udp_port", save_port, methods=["POST"])
    app.add_url_rule("/api/app/v1/index/rebuild", "app_index_rebuild", start_rebuild, methods=["POST"])
    return rebuild
