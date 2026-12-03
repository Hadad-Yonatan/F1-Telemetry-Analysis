"""Task 12: the app's verified analysis cache, its eviction order and Settings cache clearing."""

import argparse
import json
import os
import re
import shutil
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from f1_telemetry import analysis_cache, app_analysis
from f1_telemetry.analysis_cache import (
    AnalysisCache,
    CacheEntryError,
    _entry_name,
    _Request,
    clear_directory,
    summarize_directory,
)
from f1_telemetry.analysis_output import write_analysis_bundle
from f1_telemetry.app_runtime import RecordingRuntime, TERMINAL
from f1_telemetry.lap_analysis import analyze_capture
from tests.test_app_analysis import files, write_time_trial
from tests.test_app_runtime import free_port, wait_for
from tests.test_experimental_policy import write_experimental

TIME_TRIAL = 18
ENTRY = "0123456789abcdef0123456789abcdef01234567.analysis-cache.sqlite3"


def tree(root):
    """Every regular file under root with its bytes; symlinks recorded, never followed."""
    found = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_symlink():
            found[str(path.relative_to(root))] = ("link", os.readlink(path))
        elif path.is_file():
            found[str(path.relative_to(root))] = path.read_bytes()
    return found


class EvictionByUseTests(unittest.TestCase):
    """Task 11 Could-fix: pruning keeps the most recently *used* entries."""

    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="f1-cache-use-")))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.cache_dir = self.root / "cache"
        self.captures = []
        for name in ("a", "b", "c"):
            path = self.root / f"{name}.f1cap"
            write_experimental(path, TIME_TRIAL, motion=True)
            self.captures.append(path)

    def entry(self, capture):
        return self.cache_dir / _entry_name(_Request(capture, True, "auto", False))

    def test_a_verified_hit_refreshes_the_entry_so_the_least_recently_used_is_evicted(self):
        a, b, c = self.captures
        cache = AnalysisCache(self.cache_dir)
        with patch.object(analysis_cache, "MAX_ENTRIES", 2):
            expected = {}
            for capture in (a, b):
                result = analyze_capture(capture, motion="auto", cache=cache)
                expected[capture] = result
            self.assertEqual(cache.stats.stores, 2)
            now = time.time()
            # A was written long before B; by write time A would be evicted first.
            os.utime(self.entry(a), (now - 1000, now - 1000))
            os.utime(self.entry(b), (now - 500, now - 500))
            analyze_capture(a, motion="auto", cache=cache)
            self.assertEqual(cache.stats.last_outcome, "hit", cache.stats.last_reason)
            self.assertGreater(self.entry(a).stat().st_mtime, now - 60)
            analyze_capture(c, motion="auto", cache=cache)
            self.assertEqual(cache.stats.stores, 3)
        self.assertTrue(self.entry(a).exists(), "the recently used entry was evicted")
        self.assertTrue(self.entry(c).exists())
        self.assertFalse(self.entry(b).exists(), "the least recently used entry was kept")

    def test_a_rejected_entry_is_not_marked_as_used(self):
        a = self.captures[0]
        cache = AnalysisCache(self.cache_dir)
        analyze_capture(a, motion="auto", cache=cache)
        entry = self.entry(a)
        os.utime(entry, (1000, 1000))
        with patch("f1_telemetry.analysis_cache.AnalysisCache._read_entry", side_effect=CacheEntryError("bad")):
            with patch("f1_telemetry.analysis_cache.AnalysisCache._store"):
                analyze_capture(a, motion="auto", cache=cache)
        self.assertEqual(cache.stats.last_outcome, "miss")
        self.assertEqual(entry.stat().st_mtime, 1000)

    def test_failing_to_mark_use_never_fails_the_hit(self):
        a = self.captures[0]
        cache = AnalysisCache(self.cache_dir)
        expected = files_of(analyze_capture(a, motion="auto"), self.root / "uncached")
        analyze_capture(a, motion="auto", cache=cache)
        with patch("f1_telemetry.analysis_cache.os.utime", side_effect=PermissionError("read-only")):
            result = analyze_capture(a, motion="auto", cache=cache)
        self.assertEqual(cache.stats.last_outcome, "hit")
        self.assertEqual(files_of(result, self.root / "warm"), expected)


def files_of(result, path):
    write_analysis_bundle(result, path)
    return files(path)


class ClearDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="f1-cache-clear-")))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()

    def test_only_the_caches_own_regular_files_are_removed(self):
        (self.cache / ENTRY).write_bytes(b"x" * 10)
        (self.cache / ("f" * 40 + ".analysis-cache.sqlite3")).write_bytes(b"y" * 5)
        (self.cache / ".tmp-analysis-cache-abc.sqlite3").write_bytes(b"z" * 3)
        (self.cache / "notes.txt").write_bytes(b"keep")
        (self.cache / "short.analysis-cache.sqlite3").write_bytes(b"keep")
        (self.cache / "sub").mkdir()
        (self.cache / "sub" / ENTRY).write_bytes(b"keep")
        target = self.outside / "precious.f1cap"
        target.write_bytes(b"recording")
        (self.cache / ("e" * 40 + ".analysis-cache.sqlite3")).symlink_to(target)
        summary = summarize_directory(self.cache)
        self.assertEqual((summary.state, summary.entries, summary.files, summary.size_bytes), ("ok", 2, 3, 18))
        outcome = clear_directory(self.cache)
        self.assertEqual((outcome.removed, outcome.freed_bytes, outcome.skipped), (3, 18, 1))
        self.assertEqual(sorted(path.name for path in self.cache.iterdir()),
                         ["e" * 40 + ".analysis-cache.sqlite3", "notes.txt", "short.analysis-cache.sqlite3", "sub"])
        self.assertEqual(target.read_bytes(), b"recording")
        self.assertEqual((self.cache / "sub" / ENTRY).read_bytes(), b"keep")
        self.assertEqual(summarize_directory(self.cache).state, "empty")

    def test_symlinked_cache_directories_are_refused_and_nothing_is_deleted(self):
        (self.outside / ENTRY).write_bytes(b"entry elsewhere")
        link = self.root / "linked"
        link.symlink_to(self.outside, target_is_directory=True)
        for path in (link, link / "nested"):
            with self.subTest(path=path.name):
                with self.assertRaises(CacheEntryError):
                    clear_directory(path)
                self.assertEqual(summarize_directory(path).state, "unreadable")
        self.assertEqual((self.outside / ENTRY).read_bytes(), b"entry elsewhere")

    def test_missing_directory_is_empty_and_a_file_is_refused(self):
        self.assertEqual(clear_directory(self.root / "absent").removed, 0)
        self.assertEqual(summarize_directory(self.root / "absent").state, "empty")
        blocked = self.root / "blocked"
        blocked.write_bytes(b"not a directory")
        with self.assertRaises(CacheEntryError):
            clear_directory(blocked)
        self.assertEqual(blocked.read_bytes(), b"not a directory")

    def test_real_entries_are_cleared_and_the_next_analysis_regenerates(self):
        capture = self.root / "tt.f1cap"
        write_experimental(capture, TIME_TRIAL, motion=True)
        cache = AnalysisCache(self.cache)
        expected = files_of(analyze_capture(capture, motion="auto"), self.root / "uncached")
        analyze_capture(capture, motion="auto", cache=cache)
        self.assertEqual(summarize_directory(self.cache).entries, 1)
        self.assertEqual(clear_directory(self.cache).removed, 1)
        result = analyze_capture(capture, motion="auto", cache=cache)
        self.assertEqual((cache.stats.last_outcome, cache.stats.stores), ("miss", 2))
        self.assertEqual(files_of(result, self.root / "after"), expected)


class ChildFallbackTests(unittest.TestCase):
    """The analysis child: cache faults recompute; real failures are reported after one run."""

    def args(self, cache_dir):
        return argparse.Namespace(capture=Path("/nonexistent/capture.f1cap"), cache_dir=cache_dir)

    def test_a_genuine_engine_failure_is_reported_after_one_run(self):
        calls = []

        def engine(path, *, cache=None, **options):
            calls.append(cache)
            raise OSError("disk read failed")

        with tempfile.TemporaryDirectory() as directory, self.assertRaises(OSError):
            app_analysis._analyse(engine, self.args(Path(os.path.realpath(directory))), {})
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0], AnalysisCache)

    def test_cache_faults_inside_the_cache_recompute_in_the_same_single_run(self):
        calls = []
        capture = Path(os.path.realpath(tempfile.mkdtemp(prefix="f1-cache-child-")))
        self.addCleanup(shutil.rmtree, capture, ignore_errors=True)
        write_experimental(capture / "tt.f1cap", TIME_TRIAL, motion=True)

        def engine(path, *, cache=None, **options):
            calls.append(cache)
            return analyze_capture(path, cache=cache, **options)

        args = argparse.Namespace(capture=capture / "tt.f1cap", cache_dir=capture / "cache")
        with patch("f1_telemetry.analysis_cache.AnalysisCache._load", side_effect=RuntimeError("injected")), \
                patch("f1_telemetry.analysis_cache.AnalysisCache._store", side_effect=OSError("injected")):
            result, outcome = app_analysis._analyse(engine, args, {})
        self.assertEqual((len(calls), outcome), (1, "miss"))
        expected = files_of(analyze_capture(capture / "tt.f1cap", motion="auto", session_policy="time-trial"),
                            capture / "uncached")
        self.assertEqual(files_of(result, capture / "cached"), expected)

    def test_capture_errors_are_reported_exactly_once_as_without_the_cache(self):
        calls = []

        def engine(path, *, cache=None, **options):
            calls.append(cache)
            raise ValueError("capture has no eligible laps")

        with tempfile.TemporaryDirectory() as directory, self.assertRaises(ValueError):
            app_analysis._analyse(engine, self.args(Path(directory)), {})
        self.assertEqual(len(calls), 1)

    def test_cache_construction_failure_and_no_cache_dir_run_uncached(self):
        seen = []

        def engine(path, *, cache=None, **options):
            seen.append((cache, options))
            return "result"

        with patch("f1_telemetry.analysis_cache.AnalysisCache", side_effect=OSError("boom")):
            self.assertEqual(app_analysis._analyse(engine, self.args(Path("/x")), {}), ("result", "off"))
        self.assertEqual(app_analysis._analyse(engine, self.args(None), {"reference_lap": 2}), ("result", "off"))
        self.assertEqual(seen[0], (None, dict(motion="auto", session_policy="time-trial")))
        self.assertEqual(seen[1][1]["reference_lap"], 2)


class AppCacheTests(unittest.TestCase):
    """The running app (Flask test client) with its managed cache under the data folder."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.hold = self.root / "hold"
        holding = patch.dict(os.environ, {app_analysis.TEST_HOLD_ENV: str(self.hold)})
        holding.start()
        self.addCleanup(holding.stop)
        from f1_telemetry.local_app import create_app
        self.runtime = RecordingRuntime(self.root / "data", udp_port=free_port())
        self.addCleanup(self.runtime.close)
        self.client = create_app(self.runtime).test_client()
        self.token = re.search(r'name="csrf-token" content="([^"]+)"', self.client.get("/sessions").text)[1]
        self.headers = {"Origin": "http://localhost", "X-CSRF-Token": self.token}
        self.cache_dir = app_analysis.cache_root(self.runtime)
        self.capture = write_time_trial(self.runtime.captures / "tt.f1cap")
        self.capture_id = self.verified("tt.f1cap")

    # -- helpers ----------------------------------------------------------------

    def post(self, path, payload, headers=None):
        return self.client.post(path, headers=self.headers if headers is None else headers, json=payload)

    def job(self, job_id):
        return self.client.get(f"/api/app/v1/jobs/{job_id}").json["data"]["job"]

    def finished(self, job_id, timeout=30):
        return wait_for(lambda: (job := self.job(job_id)) and job["state"] in TERMINAL and job, timeout=timeout)

    def verified(self, name):
        listing = self.client.get("/api/app/v1/captures").json["data"]["captures"]
        capture_id = next(item["id"] for item in listing if item["basename"] == name)
        result = self.post(f"/api/app/v1/captures/{capture_id}/verify", {"request_id": uuid.uuid4().hex})
        self.assertEqual(self.finished(result.json["data"]["job"]["id"])["state"], "completed")
        return capture_id

    def analyse(self, selection=None):
        payload = {"request_id": uuid.uuid4().hex}
        if selection:
            payload.update(reference_lap=selection[0], comparison_laps=selection[1])
        result = self.post(f"/api/app/v1/captures/{self.capture_id}/analyze", payload)
        self.assertEqual(result.status_code, 202, result.text)
        final = self.finished(result.json["data"]["job"]["id"])
        self.assertEqual(final["state"], "ready", final)
        return final

    def bundle(self, job):
        return files(app_analysis.bundle_root(self.runtime) / job["bundle_id"])

    def direct(self, name, **selection):
        path = self.root / name
        write_analysis_bundle(analyze_capture(self.capture, motion="auto", session_policy="time-trial",
                                              **selection), path)
        return files(path)

    def entries(self):
        return sorted(path.name for path in self.cache_dir.iterdir()) if self.cache_dir.exists() else []

    def clear(self, request_id=None):
        return self.post("/api/app/v1/cache/clear", {"request_id": request_id or uuid.uuid4().hex})

    def settings(self):
        return self.client.get("/api/app/v1/settings").json["data"]

    # -- analysis with the managed cache ------------------------------------------

    def test_app_analyses_use_the_managed_cache_and_equal_the_direct_api(self):
        first = self.analyse()
        self.assertEqual(first["cache"], "miss")
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual(self.bundle(first), self.direct("direct-default"))
        # A different reference reuses the verified intermediates and recomputes the comparison.
        second = self.analyse((2, [1]))
        self.assertEqual(second["cache"], "hit")
        self.assertNotEqual(second["bundle_id"], first["bundle_id"])
        self.assertEqual(self.bundle(second), self.direct("direct-chosen", reference_lap=2, comparison_laps=[1]))
        summary = self.settings()["cache"]
        self.assertEqual((summary["state"], summary["items"]), ("ok", 1))
        self.assertGreater(summary["size_bytes"], 0)
        # The counters never enter the published artifacts.
        self.assertNotIn(b'"cache"', b"".join(self.bundle(second).values()))

    def test_corrupt_cache_entry_falls_back_and_regenerates(self):
        self.analyse()
        (entry,) = self.entries()
        data = bytearray((self.cache_dir / entry).read_bytes())
        data[len(data) // 2] ^= 0xFF
        (self.cache_dir / entry).write_bytes(bytes(data))
        job = self.analyse((2, [1]))
        self.assertEqual(job["cache"], "miss")
        self.assertEqual(self.bundle(job), self.direct("direct", reference_lap=2, comparison_laps=[1]))
        self.assertNotEqual((self.cache_dir / entry).read_bytes(), bytes(data))

    def test_unwritable_or_symlinked_cache_folder_falls_back_to_uncached(self):
        for kind in ("file", "symlink"):
            with self.subTest(kind=kind):
                if self.cache_dir.is_symlink() or self.cache_dir.is_file():
                    self.cache_dir.unlink()
                outside = self.root / f"outside-{kind}"
                if kind == "file":
                    self.cache_dir.write_bytes(b"not a folder")
                else:
                    outside.mkdir()
                    self.cache_dir.symlink_to(outside, target_is_directory=True)
                selection = None if kind == "file" else (2, [1])
                job = self.analyse(selection)
                self.assertEqual(job["cache"], "miss")
                expected = self.direct(f"direct-{kind}", **(dict(reference_lap=2, comparison_laps=[1])
                                                           if selection else {}))
                self.assertEqual(self.bundle(job), expected)
                if kind == "file":
                    self.assertEqual(self.cache_dir.read_bytes(), b"not a folder")
                else:
                    self.assertEqual(list(outside.iterdir()), [])

    # -- clearing from Settings ---------------------------------------------------

    def test_clear_removes_only_cache_entries_and_reports_truthfully(self):
        self.analyse()
        foreign = self.cache_dir / "readme.txt"
        foreign.write_bytes(b"not ours")
        protected = {name: tree(self.runtime.root / name)
                     for name in ("captures", app_analysis.BUNDLE_DIRECTORY, "library")}
        settings_file = self.runtime.settings_file.read_bytes() if self.runtime.settings_file.exists() else None
        request_id = uuid.uuid4().hex
        started = self.clear(request_id)
        self.assertIn(started.status_code, (200, 202), started.text)
        job = started.json["data"]["job"]
        self.assertEqual(job["kind"], "clear_cache")
        self.assertNotIn("percent", json.dumps(job))
        final = self.finished(job["id"])
        self.assertEqual(final["state"], "completed", final)
        self.assertIn("Analysis cache cleared: 1 file removed", final["message"])
        self.assertIn("Recordings, analysis results, the session index and settings were not changed.",
                      final["message"])
        self.assertEqual(final["outcome"]["removed"], 1)
        self.assertEqual(self.entries(), ["readme.txt"])
        self.assertEqual(foreign.read_bytes(), b"not ours")
        for name, before in protected.items():
            self.assertEqual(tree(self.runtime.root / name), before, name)
        self.assertEqual(self.runtime.settings_file.read_bytes() if self.runtime.settings_file.exists() else None,
                         settings_file)
        # A duplicate request identifier returns the same operation, never a second clear.
        again = self.clear(request_id)
        self.assertEqual(again.json["data"]["job"]["id"], job["id"])
        self.assertEqual(self.settings()["cache"]["items"], 0)
        self.assertEqual(self.settings()["cache_clear"]["id"], job["id"])
        # The published result still opens, and the next analysis stores a fresh entry.
        self.assertEqual(self.analyse((2, [1]))["cache"], "miss")
        self.assertEqual(len([name for name in self.entries() if name.endswith(".sqlite3")]), 1)
        self.assertEqual(self.finished(self.clear().json["data"]["job"]["id"])["state"], "completed")

    def test_clear_with_nothing_cached_says_so(self):
        final = self.finished(self.clear().json["data"]["job"]["id"])
        self.assertEqual(final["state"], "completed")
        self.assertIn("already empty", final["message"])
        self.assertFalse(self.cache_dir.exists())

    def test_clear_is_exclusive_with_other_operations(self):
        self.hold.touch()
        result = self.post(f"/api/app/v1/captures/{self.capture_id}/analyze", {"request_id": uuid.uuid4().hex})
        analysis = result.json["data"]["job"]
        wait_for(lambda: self.job(analysis["id"])["worker_pid"])
        busy = self.clear()
        self.assertEqual(busy.status_code, 409, busy.text)
        self.hold.unlink()
        self.assertEqual(self.finished(analysis["id"])["state"], "ready")
        # And a running clear makes analysis wait: hold the clear inside its job.
        entered, release = threading.Event(), threading.Event()
        real = analysis_cache.clear_directory

        def slow(directory):
            entered.set()
            release.wait(10)
            return real(directory)

        with patch("f1_telemetry.analysis_cache.clear_directory", side_effect=slow):
            job = self.clear().json["data"]["job"]
            self.assertTrue(entered.wait(10))
            running = self.job(job["id"])
            self.assertEqual((running["state"], running["stage"]), ("finishing", "Removing cache entries"))
            blocked = self.post(f"/api/app/v1/captures/{self.capture_id}/analyze",
                                {"request_id": uuid.uuid4().hex, "reference_lap": 2, "comparison_laps": [1]})
            self.assertEqual(blocked.status_code, 409, blocked.text)
            stop = self.post(f"/api/app/v1/jobs/{job['id']}/stop", {})
            self.assertEqual(stop.status_code, 409)
            self.assertIn("Finishing", stop.json["error"]["message"])
            release.set()
            self.assertEqual(self.finished(job["id"])["state"], "completed")

    def test_symlinked_cache_folder_is_refused_and_nothing_is_deleted(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / ENTRY).write_bytes(b"someone else's file")
        self.cache_dir.symlink_to(outside, target_is_directory=True)
        final = self.finished(self.clear().json["data"]["job"]["id"])
        self.assertEqual(final["state"], "failed")
        self.assertIn("Nothing was deleted", final["message"])
        self.assertEqual((outside / ENTRY).read_bytes(), b"someone else's file")
        self.assertTrue(self.cache_dir.is_symlink())
        self.assertEqual(self.settings()["cache"]["state"], "unreadable")

    def test_clear_requires_browser_authority_and_exact_body(self):
        self.analyse()
        for headers in ({}, {"Origin": "http://localhost"}, {"Origin": "http://evil.example", "X-CSRF-Token": self.token}):
            with self.subTest(headers=headers):
                self.assertEqual(self.post("/api/app/v1/cache/clear", {"request_id": uuid.uuid4().hex},
                                           headers).status_code, 403)
        for payload in ({}, {"request_id": "nope"}, {"request_id": uuid.uuid4().hex, "path": "/"}):
            with self.subTest(payload=payload):
                self.assertEqual(self.post("/api/app/v1/cache/clear", payload).status_code, 400)
        self.assertEqual(len(self.entries()), 1)

    def test_settings_page_shows_the_cache_and_its_truthful_copy(self):
        self.analyse()
        page = self.client.get("/settings").text
        self.assertIn('id="cache-panel"', page)
        self.assertIn('data-key="cache"', page)
        self.assertIn("1 entry", page)
        self.assertIn("Clearing deletes only these cache files. Recordings, analysis results, the session index "
                      "and settings are not touched.", page)
        self.assertNotIn(str(self.root), json.dumps(self.settings()["cache"]))


if __name__ == "__main__":
    unittest.main()
