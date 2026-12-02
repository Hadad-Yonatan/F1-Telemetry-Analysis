"""Offline demo engine: deterministic synthetic capture through the production pipeline."""

import io
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import closing, redirect_stdout
from pathlib import Path

from f1_telemetry import demo
from f1_telemetry.app_runtime import FileLease, RecordingRuntime, TERMINAL
from f1_telemetry.bundle import verify_bundle
from f1_telemetry.capture_format import iter_capture
from f1_telemetry.capture_inventory import inspect_capture
from f1_telemetry.lap_analysis import analyze_capture


def real_temp(test):
    path = Path(tempfile.mkdtemp(prefix="f1-demo-test-")).resolve()
    test.addCleanup(shutil.rmtree, path, ignore_errors=True)
    return path


def snapshot(root, *, skip=()):
    """Every file and directory under root with its bytes, excluding ``skip`` subtrees."""
    result = {}
    for directory, directories, files in os.walk(root):
        relative = Path(directory).relative_to(root)
        if any(relative == Path(part) or Path(part) in relative.parents for part in skip):
            directories[:] = []
            continue
        result[str(relative)] = "dir"
        for name in files:
            path = Path(directory) / name
            info = path.stat()
            result[str(relative / name)] = (path.read_bytes(), info.st_mtime_ns, info.st_ino)
    return result


def bundle_ids(database):
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        return [row[0] for row in connection.execute("SELECT bundle_id FROM bundles")]


class DemoCaptureTests(unittest.TestCase):
    def setUp(self):
        self.root = real_temp(self)

    def test_same_seed_gives_identical_bytes_and_other_seeds_differ(self):
        first = demo.write_demo_capture(self.root / "one.f1cap")
        second = demo.write_demo_capture(self.root / "two.f1cap")
        other = demo.write_demo_capture(self.root / "three.f1cap", seed=7)
        self.assertEqual(first.path.read_bytes(), second.path.read_bytes())
        self.assertNotEqual(first.path.read_bytes(), other.path.read_bytes())
        self.assertEqual(first.laps, second.laps)
        self.assertEqual((first.seed, other.seed), (demo.DEFAULT_SEED, 7))

    def test_never_overwrites_and_rejects_invalid_seeds(self):
        path = demo.write_demo_capture(self.root / "demo.f1cap").path
        before = path.read_bytes()
        with self.assertRaises(FileExistsError):
            demo.write_demo_capture(path)
        self.assertEqual(path.read_bytes(), before)
        for seed in (-1, 2**32, 1.5, "1", True):
            with self.subTest(seed=seed), self.assertRaises(ValueError):
                demo.write_demo_capture(self.root / f"bad-{uuid.uuid4().hex}.f1cap", seed=seed)

    def test_capture_verifies_with_the_existing_inspection(self):
        capture = demo.write_demo_capture(self.root / demo.DEMO_CAPTURE_BASENAME)
        inspection = inspect_capture(self.root, demo.DEMO_CAPTURE_BASENAME)
        self.assertEqual(inspection.status, "verified", inspection.reason)
        self.assertEqual(inspection.support, "time_trial")
        self.assertEqual(inspection.session_mode, "time-trial")
        self.assertEqual(inspection.session_count_lower_bound, 1)
        self.assertEqual((inspection.track_id, inspection.track_length_m), (demo.DEMO_TRACK_ID, capture.track_length_m))
        self.assertEqual(inspection.records_read, capture.records)
        self.assertEqual(inspection.source_size_bytes, capture.size_bytes)
        self.assertEqual(inspection.malformed_datagrams + inspection.unsupported_headers
                         + inspection.session_decode_errors + inspection.core_decode_errors, 0)
        # Only the packets the pipeline needs: no Participants (names), Event or Car Setup data.
        packet_ids = {record.payload[6] for record in iter_capture(capture.path)}
        self.assertEqual(packet_ids, {0, 1, 2, 6, 11, 13})
        self.assertTrue(all(record.sender_ip == demo.DEMO_SENDER[0] for record in iter_capture(capture.path)))

    def test_analysis_has_comparable_laps_loss_regions_and_consistency(self):
        capture = demo.write_demo_capture(self.root / demo.DEMO_CAPTURE_BASENAME)
        result = analyze_capture(capture.path, motion="auto", session_policy="time-trial")
        reasons = {row.lap_number: (row.eligible, row.reason) for row in result.session.validations}
        self.assertEqual(reasons, {1: (True, "eligible"), 2: (True, "eligible"), 3: (True, "eligible"),
                                   4: (False, "officially invalid"), 5: (True, "eligible"), 6: (False, "incomplete")})
        self.assertGreaterEqual(len(result.session.laps), 3)
        # One clear fastest valid lap is the reference; lap 4 is quicker but invalid.
        valid_times = sorted(lap.lap_time_ms for lap in capture.laps if lap.valid)
        self.assertGreater(valid_times[1] - valid_times[0], 300)
        self.assertEqual(result.reference_lap, capture.fastest_lap)
        self.assertEqual(capture.fastest_lap, 3)
        self.assertEqual([comparison.comparison_lap for comparison in result.comparisons], [1, 2, 5])
        times = {lap.lap_number: lap.lap_time_ms for lap in capture.laps}
        for comparison in result.comparisons:
            with self.subTest(lap=comparison.comparison_lap):
                self.assertTrue(comparison.regions)
                self.assertTrue(comparison.reference_events)
                self.assertGreater(max(region.time_loss_s for region in comparison.regions), 0.1)
                self.assertAlmostEqual(comparison.official_delta_s,
                                       (times[comparison.comparison_lap] - times[3]) / 1000, places=9)
        self.assertEqual(result.consistency.status, "available")
        self.assertEqual(result.motion.status, "available")
        self.assertIsNotNone(result.motion.transform)
        self.assertEqual(result.catalog_selection.status, "track_not_found")

    def test_labels_say_synthetic_demo(self):
        capture = demo.write_demo_capture(self.root / demo.DEMO_CAPTURE_BASENAME)
        for label in (demo.DEMO_LABEL, capture.label, capture.track_label, capture.driver_label,
                      demo.DEMO_CAPTURE_BASENAME):
            with self.subTest(label=label):
                self.assertIn("synthetic", label.lower())
                self.assertIn("demo", label.lower())
        self.assertIn("not real telemetry", demo.DEMO_LABEL)
        self.assertIn("fictional", demo.DEMO_TRACK_LABEL)


class BuildDemoTests(unittest.TestCase):
    def setUp(self):
        self.temp = real_temp(self)
        self.data = self.temp / "data"
        self.data.mkdir()

    def make_real_roots(self):
        """Stand-ins for the user's recordings, results, index and app state."""
        for relative, content in (("captures/user.f1cap", b"user capture"),
                                  ("analysis/" + "a" * 64 + "/analysis.json", b"{}"),
                                  ("library/telemetry.sqlite3", b"user index"),
                                  ("app/app.sqlite3", b"app state"),
                                  ("app/settings.json", b"{}")):
            path = self.data / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

    def test_build_runs_the_production_pipeline_into_demo_roots_only(self):
        self.make_real_roots()
        before = snapshot(self.data)
        stages = []
        started = time.monotonic()
        result = demo.build_demo(self.data, on_stage=stages.append)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 15, "demo generation and analysis should take a few seconds")

        roots = demo.demo_roots(self.data)
        self.assertEqual(roots.root, self.data / "demo")
        self.assertEqual(result.capture.path, roots.captures / demo.DEMO_CAPTURE_BASENAME)
        self.assertEqual(sorted(os.listdir(roots.captures)), [demo.DEMO_CAPTURE_BASENAME])
        self.assertEqual(sorted(os.listdir(roots.analysis)), [result.bundle_id])
        self.assertFalse([name for name in os.listdir(roots.root) if name.startswith(".staging-")])
        bundle = verify_bundle(result.bundle_path)
        self.assertEqual(bundle.bundle_id, result.bundle_id)
        self.assertEqual(bundle.document["capture"]["basename"], demo.DEMO_CAPTURE_BASENAME)
        self.assertEqual(bundle.document["capture"]["sha256"], result.capture_sha256)
        self.assertEqual(bundle_ids(roots.library_database), [result.bundle_id])
        self.assertEqual((result.reference_lap, result.comparison_laps, result.eligible_laps),
                         (3, (1, 2, 5), (1, 2, 3, 5)))
        self.assertFalse(result.capture_reused or result.bundle_reused)
        self.assertTrue(result.imported)
        self.assertIn("synthetic-demo", (result.bundle_path / "report.html").read_text("utf-8"))
        self.assertEqual(stages, ["Generating synthetic demo data", "Checking the demo recording", "Analysing laps",
                                  "Writing results", demo.FINISHING_STAGE])
        # The user's roots are byte-for-byte untouched; only the shared operation lock file is new.
        after = snapshot(self.data, skip=("demo",))
        self.assertEqual(set(after) - set(before), {"app/operation.lock"})
        self.assertEqual({key: value for key, value in after.items() if key in before}, before)

    def test_rerun_is_idempotent_and_analysis_is_deterministic_across_roots(self):
        first = demo.build_demo(self.data)
        analysis = (first.bundle_path / "analysis.json").read_bytes()
        capture = first.capture.path.read_bytes()

        again = demo.build_demo(self.data)
        self.assertEqual(again.bundle_id, first.bundle_id)
        self.assertTrue(again.capture_reused and again.bundle_reused)
        self.assertFalse(again.imported)
        roots = demo.demo_roots(self.data)
        self.assertEqual(sorted(os.listdir(roots.analysis)), [first.bundle_id])
        self.assertEqual(bundle_ids(roots.library_database), [first.bundle_id])

        other_root = self.temp / "other"
        other_root.mkdir()
        other = demo.build_demo(other_root)
        self.assertEqual(other.bundle_id, first.bundle_id)
        self.assertEqual((other.bundle_path / "analysis.json").read_bytes(), analysis)
        self.assertEqual(other.capture.path.read_bytes(), capture)

    def test_a_new_seed_replaces_the_previous_demo_without_duplicates(self):
        first = demo.build_demo(self.data)
        second = demo.build_demo(self.data, seed=11)
        self.assertNotEqual(second.bundle_id, first.bundle_id)
        roots = demo.demo_roots(self.data)
        self.assertEqual(sorted(os.listdir(roots.captures)), [demo.DEMO_CAPTURE_BASENAME])
        self.assertEqual(sorted(os.listdir(roots.analysis)), [second.bundle_id])
        self.assertEqual(bundle_ids(roots.library_database), [second.bundle_id])
        self.assertEqual(second.capture.seed, 11)

    def test_damaged_published_demo_is_regenerated(self):
        first = demo.build_demo(self.data)
        (first.bundle_path / "analysis.json").write_bytes(b"{}")
        roots = demo.demo_roots(self.data)
        roots.library_database.unlink()
        again = demo.build_demo(self.data)
        self.assertEqual(again.bundle_id, first.bundle_id)
        self.assertFalse(again.bundle_reused)
        self.assertTrue(again.imported)
        verify_bundle(again.bundle_path)
        self.assertEqual(bundle_ids(roots.library_database), [first.bundle_id])

    def test_busy_operation_lease_is_a_clean_409_and_changes_nothing(self):
        (self.data / "app").mkdir()
        lease = FileLease(self.data / "app" / "operation.lock")
        self.addCleanup(lease.close)
        for action in (demo.build_demo, demo.reset_demo):
            with self.subTest(action=action.__name__), self.assertRaises(demo.DemoError) as caught:
                action(self.data)
            self.assertEqual(caught.exception.status, 409)
            self.assertEqual(str(caught.exception), demo.BUSY)
        self.assertFalse((self.data / "demo").exists())

    def test_a_caller_held_lease_must_be_this_roots_operation_lease(self):
        (self.data / "app").mkdir()
        foreign = FileLease(self.temp / "other.lock")
        self.addCleanup(foreign.close)
        with self.assertRaises(demo.DemoError) as caught:
            demo.build_demo(self.data, lease=foreign)
        self.assertEqual(caught.exception.status, 409)
        self.assertFalse((self.data / "demo").exists())

        held = FileLease(self.data / "app" / "operation.lock")
        self.addCleanup(held.close)
        result = demo.build_demo(self.data, lease=held)
        self.assertTrue(result.bundle_path.is_dir())
        self.assertGreaterEqual(held.fd, 0, "the caller's lease stays open")
        self.assertTrue(demo.reset_demo(self.data, lease=held))

    def test_cancel_before_publication_publishes_nothing(self):
        for stage in ("Generating synthetic demo data", "Analysing laps", "Writing results"):
            stop = threading.Event()

            def on_stage(text, stage=stage, stop=stop):
                if text == stage:
                    stop.set()

            with self.subTest(stage=stage), self.assertRaises(demo.DemoError) as caught:
                demo.build_demo(self.data, stop=stop, on_stage=on_stage)
            self.assertEqual((caught.exception.status, str(caught.exception)), (409, demo.CANCELLED))
            roots = demo.demo_roots(self.data)
            self.assertEqual(os.listdir(roots.captures), [])
            self.assertEqual(os.listdir(roots.analysis), [])
            self.assertFalse(roots.library_database.exists())
            self.assertEqual(sorted(os.listdir(roots.root)), ["analysis", "captures", "library"])

    def test_refused_publication_cancels_and_keeps_the_previous_demo(self):
        first = demo.build_demo(self.data)
        before = snapshot(self.data / "demo")
        with self.assertRaises(demo.DemoError) as caught:
            demo.build_demo(self.data, seed=5, begin_publishing=lambda: False)
        self.assertEqual(str(caught.exception), demo.CANCELLED)
        self.assertEqual(snapshot(self.data / "demo"), before)
        self.assertEqual(bundle_ids(demo.demo_roots(self.data).library_database), [first.bundle_id])

    def test_reset_removes_only_the_demo_roots(self):
        self.make_real_roots()
        demo.build_demo(self.data)
        before = snapshot(self.data, skip=("demo",))
        self.assertTrue(demo.reset_demo(self.data))
        self.assertFalse((self.data / "demo").exists())
        self.assertEqual(snapshot(self.data), before)
        self.assertFalse(demo.reset_demo(self.data))

    def test_symlinked_demo_or_data_roots_are_refused(self):
        outside = self.temp / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_bytes(b"keep")
        (self.data / "demo").symlink_to(outside, target_is_directory=True)
        for action in (demo.build_demo, demo.reset_demo):
            with self.subTest(action=action.__name__), self.assertRaises(demo.AppError):
                action(self.data)
        self.assertEqual(sorted(os.listdir(outside)), ["keep.txt"])

        link = self.temp / "linked-data"
        link.symlink_to(self.data, target_is_directory=True)
        (self.data / "demo").unlink()
        with self.assertRaises(demo.AppError):
            demo.build_demo(link)
        self.assertFalse((self.data / "demo").exists())


class DemoCommandTests(unittest.TestCase):
    def test_build_and_reset_from_the_command_line(self):
        data = real_temp(self) / "data"
        data.mkdir()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(demo.main(["build", "--data-dir", str(data)]), 0)
            self.assertEqual(demo.main(["build", "--data-dir", str(data), "--seed", "-1"]), 1)
            self.assertEqual(demo.main(["reset", "--data-dir", str(data)]), 0)
        self.assertIn("not real telemetry", output.getvalue())
        self.assertIn("demo seed must be", output.getvalue())
        self.assertFalse((data / "demo").exists())


class DemoJobsTests(unittest.TestCase):
    def setUp(self):
        self.data = real_temp(self) / "data"
        self.runtime = RecordingRuntime(self.data)
        self.addCleanup(self.runtime.close)
        self.jobs = demo.DemoJobs(self.runtime)

    def wait(self, job_id, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.runtime.status(job_id)
            if job["state"] in TERMINAL:
                return job
            time.sleep(0.02)
        self.fail("demo job did not finish")

    def test_build_and_reset_run_as_the_apps_background_operation(self):
        request = uuid.uuid4().hex
        job = self.jobs.start(request)
        self.assertEqual(job["kind"], demo.KIND_BUILD)
        self.assertEqual(self.jobs.start(request)["id"], job["id"], "a repeated request returns the same operation")
        with self.assertRaises(demo.AppError) as caught:
            self.jobs.start(uuid.uuid4().hex)
        self.assertEqual(caught.exception.status, 409)
        done = self.wait(job["id"])
        self.assertEqual(done["state"], "completed", done["message"])
        self.assertEqual(done["outcome"]["reference_lap"], 3)
        self.assertEqual(done["label"], demo.DEMO_LABEL)
        bundle_id = done["outcome"]["bundle_id"]
        self.assertTrue((self.data / "demo" / "analysis" / bundle_id / "bundle.json").is_file())
        # The user's index and results roots are not created or touched by the demo.
        self.assertFalse((self.data / "analysis").exists())
        self.assertFalse(self.runtime.library_database.exists())

        again = self.wait(self.jobs.start(uuid.uuid4().hex)["id"])
        self.assertEqual(again["outcome"]["bundle_id"], bundle_id)

        reset = self.wait(self.jobs.reset(uuid.uuid4().hex)["id"])
        self.assertEqual((reset["state"], reset["outcome"]), ("completed", {"removed": True}))
        self.assertFalse((self.data / "demo").exists())

    def test_busy_when_another_operation_holds_the_lease(self):
        lease = FileLease(self.runtime.operation_lock)
        try:
            for action in (self.jobs.start, self.jobs.reset):
                with self.subTest(action=action.__name__), self.assertRaises(demo.AppError) as caught:
                    action(uuid.uuid4().hex)
                self.assertEqual(caught.exception.status, 409)
        finally:
            lease.close()
        self.assertFalse((self.data / "demo").exists())

    def test_cancel_before_publication_records_cancelled(self):
        stages = threading.Event()
        original = demo.write_demo_capture

        def slow_capture(*args, **kwargs):
            stages.set()
            time.sleep(0.3)
            return original(*args, **kwargs)

        demo.write_demo_capture = slow_capture
        self.addCleanup(setattr, demo, "write_demo_capture", original)
        job = self.jobs.start(uuid.uuid4().hex)
        self.assertTrue(stages.wait(5))
        self.runtime.stop(job["id"])
        done = self.wait(job["id"])
        self.assertEqual(done["state"], "cancelled")
        self.assertEqual(os.listdir(self.data / "demo" / "captures"), [])
        self.assertEqual(os.listdir(self.data / "demo" / "analysis"), [])


if __name__ == "__main__":
    unittest.main()
