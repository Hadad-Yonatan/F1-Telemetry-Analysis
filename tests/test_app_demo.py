"""Open Demo routes (Task 13B): guards, busy, duplicates, cancel/finishing, laps, isolation, labels."""

import hashlib
import os
import re
import sqlite3
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from f1_telemetry import demo as demo_module
from f1_telemetry import library as library_module
from f1_telemetry.app_runtime import TERMINAL, FileLease, RecordingRuntime
from f1_telemetry.demo import build_demo, demo_roots
from f1_telemetry.local_app import create_app
from tests.test_app_runtime import free_port, wait_for

README = Path(__file__).resolve().parents[1] / "README.md"


def tree(path: Path) -> dict:
    """Every file below path with its SHA-256 (empty when missing)."""
    if not path.exists():
        return {}
    return {str(item.relative_to(path)): hashlib.sha256(item.read_bytes()).hexdigest()
            for item in sorted(path.rglob("*")) if item.is_file()}


class DemoRouteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="t13b-demo-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "data"
        self.runtime = RecordingRuntime(self.root, udp_port=free_port(), connection_timeout=5)
        self.addCleanup(self.runtime.close)
        self.app = create_app(self.runtime)
        self.client = self.app.test_client()
        token = re.search(r'name="csrf-token" content="([^"]+)"', self.client.get("/demo").text)[1]
        self.headers = {"Origin": "http://localhost", "X-CSRF-Token": token}

    def post(self, url, payload=None, headers=None):
        return self.client.post(url, headers=self.headers if headers is None else headers,
                                json={"request_id": uuid.uuid4().hex} if payload is None else payload)

    def finish(self, job):
        return wait_for(lambda: (now := self.client.get(f"/api/app/v1/jobs/{job['id']}").json["data"]["job"])
                        and now["state"] in TERMINAL and now, timeout=30)

    def open_demo(self, payload=None):
        response = self.post("/api/app/v1/demo", payload)
        self.assertIn(response.status_code, (200, 202), response.json)
        return self.finish(response.json["data"]["job"])

    def state(self):
        return self.client.get("/api/app/v1/demo").json["data"]

    # -- guards ---------------------------------------------------------------------

    def test_mutations_require_origin_token_host_and_exact_fields(self):
        for url in ("/api/app/v1/demo", "/api/app/v1/demo/reset"):
            with self.subTest(url=url):
                self.assertEqual(self.post(url, headers={}).status_code, 403)
                self.assertEqual(self.post(url, headers={"Origin": "http://evil.example",
                                                         "X-CSRF-Token": self.headers["X-CSRF-Token"]}).status_code, 403)
                self.assertEqual(self.post(url, headers={**self.headers, "X-CSRF-Token": "wrong"}).status_code, 403)
                foreign = self.client.post(url, headers={**self.headers, "Host": "evil.example"},
                                           json={"request_id": uuid.uuid4().hex})
                self.assertEqual(foreign.status_code, 400)
                self.assertEqual(self.post(url, {"request_id": uuid.uuid4().hex, "path": "/tmp"}).status_code, 400)
                self.assertEqual(self.post(url, {"request_id": "not-an-id"}).status_code, 400)
        self.assertEqual(self.post("/api/app/v1/demo", {"request_id": uuid.uuid4().hex, "seed": 1}).status_code, 400)
        self.assertFalse((self.root / "demo").exists())

    def test_only_the_demo_page_gets_a_token_among_new_pages_and_every_demo_page_is_labelled(self):
        page = self.client.get("/demo").text
        self.assertIn("Synthetic demo — not real telemetry", page)
        self.assertIn("Synthetic demo circuit (fictional)", page)
        self.assertIn('href="/demo"', self.client.get("/sessions").text)
        self.assertEqual(self.client.get("/demo/workspace").status_code, 404)

    # -- the build as the app's single background operation ------------------------------

    def test_open_builds_through_the_lease_and_the_workspace_reads_only_the_demo_index(self):
        final = self.open_demo()
        self.assertEqual(final["state"], "completed", final)
        self.assertEqual(final["kind"], "demo")
        data = self.state()["demo"]
        self.assertEqual((data["reference_lap"], data["comparison_laps"]), (3, [1, 2, 5]))
        self.assertEqual([lap["eligible"] for lap in data["laps"]], [True, True, True, False, True, False])
        self.assertEqual(data["default"], {"reference_lap": 3, "comparison_laps": [1, 2, 5]})

        page = self.client.get("/demo/workspace")
        self.assertEqual(page.status_code, 200)
        text = page.text
        self.assertIn("Synthetic demo — not real telemetry", text)
        self.assertIn('id="workspace-identity">Synthetic demo circuit (fictional)<', text)
        self.assertEqual(re.findall(r'href="/demo/workspace\?lap=(\d+)"', text), ["1", "2", "5"])
        self.assertIn("against lap 3", text)
        self.assertNotIn(">Track 99", text)
        self.assertIn(f'/demo/artifacts/{data["bundle_id"]}/report.html"', text)
        traces = self.client.get("/api/app/v1/demo/traces?lap=5").json["data"]
        self.assertEqual((traces["reference"]["lap_number"], traces["comparison"]["lap_number"]), (3, 5))
        self.assertIn('download="synthetic-demo-report.html"', text)
        self.assertNotIn("/sessions/", text)  # demo links stay within the demo pages
        # The real library knows nothing about the demo.
        self.assertEqual(self.client.get(f"/workspace/{data['bundle_id']}").status_code, 404)
        self.assertEqual(self.client.get(f"/sessions/{data['bundle_id']}").status_code, 404)

    def test_artifacts_follow_the_sandbox_and_download_rules(self):
        self.open_demo()
        bundle_id = self.state()["demo"]["bundle_id"]
        url = f"/demo/artifacts/{bundle_id}/report.html"
        download = self.client.get(url)
        self.assertEqual(download.status_code, 200)
        self.assertIn("sandbox", download.headers["Content-Security-Policy"])
        self.assertEqual(download.headers["Content-Disposition"], 'attachment; filename="synthetic-demo-report.html"')
        framed = self.client.get(url + "?embed=1", headers={"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin"})
        self.assertNotIn("Content-Disposition", framed.headers)
        self.assertEqual(self.client.get(f"/demo/artifacts/{bundle_id}/analysis.json").status_code, 200)
        for bad in (f"/demo/artifacts/{'0' * 64}/report.html", f"/demo/artifacts/{bundle_id}/..%2Fx.html",
                    f"/demo/artifacts/{bundle_id}/manifest.txt", "/demo/artifacts/NOTHEX/report.html"):
            self.assertEqual(self.client.get(bad).status_code, 404, bad)

    def test_busy_lease_returns_409_and_changes_nothing(self):
        lease = FileLease(self.runtime.operation_lock)
        try:
            response = self.post("/api/app/v1/demo")
        finally:
            lease.close()
        self.assertEqual(response.status_code, 409)
        self.assertFalse((self.root / "demo").exists())

    def test_duplicate_request_id_returns_the_same_operation(self):
        request_id = uuid.uuid4().hex
        first = self.post("/api/app/v1/demo", {"request_id": request_id}).json["data"]["job"]
        second = self.post("/api/app/v1/demo", {"request_id": request_id}).json["data"]["job"]
        self.assertEqual(first["id"], second["id"])
        self.finish(first)
        again = self.post("/api/app/v1/demo", {"request_id": request_id}).json["data"]["job"]
        self.assertEqual(again["id"], first["id"])
        # The same ID for another kind of operation is refused.
        self.assertEqual(self.post("/api/app/v1/demo/reset", {"request_id": request_id}).status_code, 409)

    def test_second_operation_while_building_is_busy(self):
        gate, entered = threading.Event(), threading.Event()
        original = demo_module.write_demo_capture

        def held(*args, **kwargs):
            entered.set()
            gate.wait(10)
            return original(*args, **kwargs)

        with patch.object(demo_module, "write_demo_capture", held):
            job = self.post("/api/app/v1/demo").json["data"]["job"]
            self.assertTrue(entered.wait(10))
            self.assertEqual(self.post("/api/app/v1/demo").status_code, 409)
            self.assertEqual(self.post("/api/app/v1/demo/reset").status_code, 409)
            status = self.client.get(f"/api/app/v1/jobs/{job['id']}").json["data"]["job"]
            self.assertEqual(status["stage"], "Generating synthetic demo data")
            self.assertIn("elapsed_seconds", status)
            # Sessions reports the running demo truthfully.
            captures = self.client.get("/api/app/v1/captures").json["data"]
            self.assertEqual(captures["job"]["kind"], "demo")
            gate.set()
            self.assertEqual(self.finish(job)["state"], "completed")

    def test_cancel_before_publication_changes_nothing(self):
        gate, entered = threading.Event(), threading.Event()
        original = demo_module.write_demo_capture

        def held(*args, **kwargs):
            entered.set()
            gate.wait(10)
            return original(*args, **kwargs)

        with patch.object(demo_module, "write_demo_capture", held):
            job = self.post("/api/app/v1/demo").json["data"]["job"]
            self.assertTrue(entered.wait(10))
            stopped = self.client.post(f"/api/app/v1/jobs/{job['id']}/stop", headers=self.headers, json={})
            self.assertEqual(stopped.status_code, 202)
            gate.set()
            final = self.finish(job)
        self.assertEqual(final["state"], "cancelled", final)
        roots = demo_roots(self.root)
        self.assertFalse(roots.capture.exists())
        self.assertEqual(list(roots.analysis.iterdir()), [])
        self.assertIsNone(self.state()["demo"])

    def test_cancel_after_publication_began_is_refused_as_finishing(self):
        gate, entered = threading.Event(), threading.Event()
        original = library_module.import_bundles

        def held(*args, **kwargs):
            entered.set()
            gate.wait(10)
            return original(*args, **kwargs)

        with patch.object(library_module, "import_bundles", held):
            job = self.post("/api/app/v1/demo").json["data"]["job"]
            self.assertTrue(entered.wait(10))
            refused = self.client.post(f"/api/app/v1/jobs/{job['id']}/stop", headers=self.headers, json={})
            self.assertEqual(refused.status_code, 409)
            self.assertIn("Finishing", refused.json["error"]["message"])
            status = self.client.get(f"/api/app/v1/jobs/{job['id']}").json["data"]["job"]
            self.assertEqual(status["state"], "finishing")
            gate.set()
            self.assertEqual(self.finish(job)["state"], "completed")

    # -- choosing laps ----------------------------------------------------------------

    def test_chosen_laps_are_validated_and_replace_the_single_demo_result(self):
        fields = lambda reference, laps: {"request_id": uuid.uuid4().hex, "reference_lap": reference,  # noqa: E731
                                          "comparison_laps": laps}
        self.assertEqual(self.post("/api/app/v1/demo", fields(1, [3])).status_code, 409)  # not opened yet
        self.open_demo()
        for reference, laps, status in ((4, [3], 422), (6, [3], 422), (1, [1], 422), (1, [], 422),
                                        (1, [9], 422), ("1", [3], 400), (1, "3", 400), (1, [3, 3], 422)):
            with self.subTest(reference=reference, laps=laps):
                self.assertEqual(self.post("/api/app/v1/demo", fields(reference, laps)).status_code, status)
        final = self.open_demo(fields(1, [5, 3]))
        self.assertEqual(final["state"], "completed", final)
        data = self.state()["demo"]
        self.assertEqual((data["reference_lap"], data["comparison_laps"]), (1, [3, 5]))
        self.assertEqual(len(list(demo_roots(self.root).analysis.iterdir())), 1)
        page = self.client.get("/demo/workspace").text
        self.assertEqual(re.findall(r'href="/demo/workspace\?lap=(\d+)"', page), ["3", "5"])
        self.assertIn("against lap 1", page)

    # -- isolation and reset ---------------------------------------------------------------

    def test_real_recordings_library_and_results_are_untouched_and_reset_removes_only_the_demo(self):
        (self.root / "captures" / "real.f1cap").write_bytes(b"real capture bytes")
        (self.root / "analysis").mkdir(exist_ok=True)
        (self.root / "analysis" / "keep.txt").write_text("real result")
        real = {name: tree(self.root / name) for name in ("captures", "library", "analysis")}
        with sqlite3.connect(self.runtime.state_dir / "app.sqlite3") as db:
            captures_before = db.execute("SELECT * FROM captures ORDER BY id").fetchall()
        self.open_demo()
        self.assertTrue(demo_roots(self.root).library_database.exists())
        reset = self.post("/api/app/v1/demo/reset")
        final = self.finish(reset.json["data"]["job"])
        self.assertEqual((final["kind"], final["state"]), ("demo-reset", "completed"))
        self.assertFalse((self.root / "demo").exists())
        self.assertEqual({name: tree(self.root / name) for name in ("captures", "library", "analysis")}, real)
        with sqlite3.connect(self.runtime.state_dir / "app.sqlite3") as db:
            self.assertEqual(db.execute("SELECT * FROM captures ORDER BY id").fetchall(), captures_before)
        self.assertIsNone(self.state()["demo"])
        second = self.finish(self.post("/api/app/v1/demo/reset").json["data"]["job"])
        self.assertEqual(second["message"], "There was no demo data to remove.")

    def test_symlinked_or_damaged_demo_folders_are_never_read(self):
        outside = self.root.parent / "elsewhere"
        outside.mkdir()
        build_demo(outside)
        (self.root / "demo").symlink_to(outside / "demo", target_is_directory=True)
        self.assertIsNone(self.state()["demo"])
        self.assertEqual(self.client.get("/demo/workspace").status_code, 404)
        os.unlink(self.root / "demo")
        build_demo(self.root)
        demo_roots(self.root).library_database.write_bytes(b"not a database" * 100)
        self.assertIsNone(self.state()["demo"])
        self.assertEqual(self.client.get("/demo/workspace").status_code, 404)
        # Opening the demo again rebuilds the damaged index.
        self.assertEqual(self.open_demo()["state"], "completed")
        self.assertIsNotNone(self.state()["demo"])


class DemoEngineRepairTests(unittest.TestCase):
    def test_a_corrupt_demo_index_is_rebuilt(self):
        with tempfile.TemporaryDirectory(prefix="t13b-demo-engine-") as temp:
            root = Path(temp).resolve()
            first = build_demo(root)
            database = demo_roots(root).library_database
            for suffix in ("-wal", "-shm"):
                Path(f"{database}{suffix}").write_bytes(b"stale")
            database.write_bytes(os.urandom(4096))
            again = build_demo(root)
            self.assertEqual(again.bundle_id, first.bundle_id)
            self.assertTrue(again.imported)
            with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
                self.assertEqual(db.execute("SELECT bundle_id FROM bundles").fetchall(), [(first.bundle_id,)])


class ReadmeImageTests(unittest.TestCase):
    def test_every_local_readme_image_exists_and_the_set_stays_small(self):
        text = README.read_text(encoding="utf-8")
        images = re.findall(r"!\[[^\]]*\]\(([^)\s]+)\)", text)
        self.assertTrue(images, "README should show screenshots")
        total = 0
        for target in images:
            self.assertFalse(re.match(r"[a-z]+:", target), f"README image must be local: {target}")
            path = README.parent / target
            self.assertTrue(path.is_file(), target)
            self.assertEqual(path.read_bytes()[:8], b"\x89PNG\r\n\x1a\n", target)
            total += path.stat().st_size
        self.assertLess(total, 2 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
