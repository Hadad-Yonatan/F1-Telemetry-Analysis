"""Browser recording inventory: registry migration, organization and background verification."""

import json
import os
import re
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from f1_telemetry import app_inventory
from f1_telemetry.app_runtime import APP_STATE_VERSION, AppError, FileLease, RecordingRuntime, TERMINAL
from f1_telemetry.capture_format import CaptureWriter
from f1_telemetry.library import import_bundles
from tests.test_app_runtime import bound, free_port, wait_for
from tests.test_capture import make_packet
from tests.test_capture_inventory import session_packet
from tests.test_library import write_fixture

real_inspect = app_inventory.inspect_capture


def write_capture(path, packets=(), created=1_700_000_000_000_000_000):
    with CaptureWriter(path, created_unix_ns=created) as writer:
        for index, packet in enumerate(packets):
            writer.write_datagram(packet, ("127.0.0.1", 20777), captured_unix_ns=created + index * 1_000_000_000)
    return path


def rows(database, sql, *args):
    with closing(sqlite3.connect(database)) as db:
        return db.execute(sql, args).fetchall()


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class InventoryApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.port = free_port()
        self.open()

    def open(self):
        from f1_telemetry.local_app import create_app
        self.runtime = RecordingRuntime(self.root / "data", udp_port=self.port)
        self.addCleanup(self.runtime.close)
        self.client = create_app(self.runtime).test_client()
        self.token = re.search(r'name="csrf-token" content="([^"]+)"', self.client.get("/sessions").text)[1]
        self.headers = {"Origin": "http://localhost", "X-CSRF-Token": self.token}

    def restart(self):
        self.runtime.close()
        self.open()

    def items(self):
        result = self.client.get("/api/app/v1/captures")
        self.assertEqual(result.status_code, 200, result.text)
        return {item["basename"]: item for item in result.json["data"]["captures"]}

    def post(self, path, payload):
        return self.client.post(path, headers=self.headers, json=payload)

    def verify(self, capture_id, request_id=None):
        return self.post(f"/api/app/v1/captures/{capture_id}/verify", {"request_id": request_id or uuid.uuid4().hex})

    def finished(self, job_id):
        return wait_for(lambda: (job := self.client.get(f"/api/app/v1/jobs/{job_id}").json["data"]["job"])
                        and job["state"] in TERMINAL and job)

    def verified(self, capture_id):
        result = self.verify(capture_id)
        self.assertEqual(result.status_code, 202, result.text)
        return self.finished(result.json["data"]["job"]["id"])

    # -- registry ----------------------------------------------------------

    def test_migration_from_version_one_keeps_rows_and_is_versioned(self):
        self.runtime.close()
        database = self.root / "legacy" / "app" / "app.sqlite3"
        database.parent.mkdir(parents=True)
        with closing(sqlite3.connect(database)) as db, db:
            db.executescript("""
                CREATE TABLE captures (id TEXT PRIMARY KEY, basename TEXT UNIQUE NOT NULL, state TEXT NOT NULL);
                CREATE TABLE jobs (id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, kind TEXT NOT NULL,
                    capture_id TEXT REFERENCES captures(id), state TEXT NOT NULL, created REAL NOT NULL,
                    updated REAL NOT NULL, snapshot TEXT NOT NULL);
                PRAGMA user_version=1;""")
            capture_id = uuid.uuid4().hex
            db.execute("INSERT INTO captures VALUES (?, ?, 'saved')", (capture_id, f"{capture_id}.f1cap"))
        runtime = RecordingRuntime(self.root / "legacy", udp_port=self.port)
        runtime.close()
        self.assertEqual(rows(database, "PRAGMA user_version")[0][0], APP_STATE_VERSION)
        self.assertEqual(rows(database, "SELECT id, state, display_name, archived FROM captures"),
                         [(capture_id, "saved", None, 0)])
        self.assertEqual(rows(database, "SELECT COUNT(*) FROM capture_verifications"), [(0,)])
        # Reopening a migrated database is a no-op.
        RecordingRuntime(self.root / "legacy", udp_port=self.port).close()
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("PRAGMA user_version=99")
        with self.assertRaises(AppError):
            RecordingRuntime(self.root / "legacy", udp_port=self.port)
        self.open()

    def test_ids_are_random_stable_and_independent_of_names_and_session(self):
        captures = self.runtime.captures
        packet = session_packet(uid=42)
        write_capture(captures / "a.f1cap", [packet])
        write_capture(captures / "b.f1cap", [packet])
        first = self.items()
        ids = {item["id"] for item in first.values()}
        self.assertEqual(len(ids), 2)
        for name, item in first.items():
            self.assertRegex(item["id"], r"^[0-9a-f]{32}$")
            self.assertNotIn(item["id"], name)
        for item in first.values():
            self.verified(item["id"])
        self.restart()
        self.assertEqual({name: item["id"] for name, item in self.items().items()},
                         {name: item["id"] for name, item in first.items()})

    def test_rename_archive_unarchive_persist_without_touching_raw_files(self):
        path = write_capture(self.runtime.captures / "stint.f1cap", [session_packet()])
        before = path.read_bytes(), path.stat().st_mtime_ns
        item = self.items()["stint.f1cap"]
        result = self.post(f"/api/app/v1/captures/{item['id']}/name", {"display_name": "  Monza   quali  "})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json["data"]["capture"]["display_name"], "Monza quali")
        self.assertEqual(self.post(f"/api/app/v1/captures/{item['id']}/archive", {"archived": True}).status_code, 200)
        self.restart()
        item = self.items()["stint.f1cap"]
        self.assertEqual((item["display_name"], item["archived"]), ("Monza quali", True))
        self.assertEqual(self.post(f"/api/app/v1/captures/{item['id']}/archive", {"archived": False}).status_code, 200)
        self.assertEqual(self.post(f"/api/app/v1/captures/{item['id']}/name", {"display_name": " "}).status_code, 200)
        item = self.items()["stint.f1cap"]
        self.assertEqual((item["display_name"], item["archived"]), (None, False))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(sorted(os.listdir(self.runtime.captures)), ["stint.f1cap"])
        for payload, status in (({"display_name": "x" * 121}, 400), ({"display_name": "bad\x07"}, 400),
                                ({"display_name": 5}, 400), ({"display_name": "a", "path": "/etc"}, 400)):
            with self.subTest(payload=payload):
                self.assertEqual(self.post(f"/api/app/v1/captures/{item['id']}/name", payload).status_code, status)
        for payload in ({"archived": 1}, {"archived": "true"}, {}):
            self.assertEqual(self.post(f"/api/app/v1/captures/{item['id']}/archive", payload).status_code, 400)
        self.assertEqual(self.post(f"/api/app/v1/captures/{uuid.uuid4().hex}/archive", {"archived": True}).status_code, 404)
        self.assertEqual(self.post("/api/app/v1/captures/..%2Fetc/archive", {"archived": True}).status_code, 404)
        self.assertEqual(self.post("/api/app/v1/captures/NOTANID/archive", {"archived": True}).status_code, 400)

    # -- verification ------------------------------------------------------

    def test_verified_metadata_states_and_library_result_link(self):
        bundle = write_fixture(self.root / "fixtures", "bundle")
        import_bundles(self.runtime.library_database, [bundle])
        shutil.copy(self.root / "fixtures" / "sample.f1cap", self.runtime.captures / "analysed.f1cap")
        write_capture(self.runtime.captures / "trial.f1cap", [session_packet(track=10, length=7004, mode=18)] * 3)
        write_capture(self.runtime.captures / "two.f1cap", [session_packet(uid=1), session_packet(uid=2)])
        (self.runtime.captures / "cut.f1cap").write_bytes((self.runtime.captures / "trial.f1cap").read_bytes()[:-3])
        items = self.items()
        self.assertTrue(all(item["integrity"] == "unverified" and item["analysis"] is None
                            and item["created_unix_ns"] is None and item["track"] is None for item in items.values()))
        for item in items.values():
            self.assertEqual(self.verified(item["id"])["state"], "completed")
        items = self.items()
        self.assertEqual(items["analysed.f1cap"]["analysis"], "ready")
        self.assertEqual(len(items["analysed.f1cap"]["results"]), 1)
        self.assertEqual(self.client.get(f"/sessions/{items['analysed.f1cap']['results'][0]['bundle_id']}").status_code, 200)
        self.assertIsNone(items["analysed.f1cap"]["session"], "no session evidence stays unknown")
        self.assertEqual(items["two.f1cap"]["session"], "Multiple sessions")
        trial = items["trial.f1cap"]
        self.assertEqual((trial["integrity"], trial["analysis"], trial["session"]), ("verified", "unanalysed", "Time Trial"))
        self.assertEqual(trial["created_unix_ns"], "1700000000000000000")
        self.assertEqual(trial["observed_duration_ns"], "2000000000")
        self.assertTrue(trial["track"])
        self.assertEqual((items["two.f1cap"]["integrity"], items["two.f1cap"]["problem"], items["two.f1cap"]["analysis"]),
                         ("invalid", "More than one session recorded", None))
        self.assertEqual((items["cut.f1cap"]["integrity"], items["cut.f1cap"]["problem"]), ("invalid", "Truncated file"))
        self.assertIsNone(items["cut.f1cap"]["created_unix_ns"])
        with closing(sqlite3.connect(self.runtime.database)) as db, db:
            db.execute("UPDATE captures SET analysis_state='failed' WHERE id=?", (trial["id"],))
            db.execute("UPDATE captures SET state='interrupted' WHERE id=?", (items["cut.f1cap"]["id"],))
        self.restart()
        items = self.items()
        self.assertEqual(items["trial.f1cap"]["analysis"], "failed")
        self.assertEqual((items["cut.f1cap"]["integrity"], items["cut.f1cap"]["recording_interrupted"]), ("invalid", True))
        self.assertEqual(rows(self.runtime.database, "SELECT COUNT(*) FROM capture_verifications WHERE sha256 IS NOT NULL"), [(3,)])

    def test_changed_identity_invalidates_persisted_metadata(self):
        path = write_capture(self.runtime.captures / "lap.f1cap", [session_packet()])
        capture_id = self.items()["lap.f1cap"]["id"]
        self.verified(capture_id)
        self.assertEqual(self.items()["lap.f1cap"]["integrity"], "verified")
        with path.open("ab") as file:
            file.write(b"x")
        item = self.items()["lap.f1cap"]
        self.assertEqual((item["integrity"], item["changed_since_verification"], item["track"]), ("unverified", True, None))
        self.assertEqual(rows(self.runtime.database, "SELECT COUNT(*) FROM capture_verifications"), [(0,)])
        # Same size and mtime but a different inode is also a different file.
        self.verified(capture_id)
        info = path.stat()
        replacement = path.with_suffix(".tmp")
        replacement.write_bytes(path.read_bytes())
        os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
        os.replace(replacement, path)
        self.assertEqual(self.items()["lap.f1cap"]["integrity"], "unverified")

    def test_interrupted_recording_and_restart_marks_running_verification_interrupted(self):
        capture_id = uuid.uuid4().hex
        write_capture(self.runtime.captures / f"{capture_id}.f1cap", [make_packet(2)])
        job_id = uuid.uuid4().hex
        snapshot = dict(id=job_id, kind="verify", capture_id=capture_id, state="verifying", created=time.time())
        with closing(sqlite3.connect(self.runtime.database)) as db, db:
            db.execute("INSERT INTO captures (id, basename, state) VALUES (?, ?, 'interrupted')",
                       (capture_id, f"{capture_id}.f1cap"))
            db.execute("INSERT INTO jobs VALUES (?, ?, 'verify', ?, 'verifying', 0, 0, ?)",
                       (job_id, uuid.uuid4().hex, capture_id, json.dumps(snapshot)))
        self.restart()
        self.assertEqual(self.client.get(f"/api/app/v1/jobs/{job_id}").json["data"]["job"]["state"], "interrupted")
        item = self.items()[f"{capture_id}.f1cap"]
        self.assertEqual(item["integrity"], "interrupted")
        # Verification jobs never appear as the recording board's last operation.
        self.assertIsNone(self.client.get("/api/app/v1/status").json["data"]["job"])
        self.assertEqual(rows(self.runtime.database, "SELECT state FROM captures WHERE id=?", capture_id), [("interrupted",)])

    def blocking_inspect(self, entered, release, finish_first=False):
        def inspect(*args, **kwargs):
            if finish_first:
                result = real_inspect(*args, **kwargs)
                entered.set()
                release.wait(5)
                return result
            entered.set()
            release.wait(5)
            return real_inspect(*args, **kwargs)
        return patch.object(app_inventory, "inspect_capture", side_effect=inspect)

    def test_busy_duplicate_request_and_cancel_store_nothing(self):
        for name in ("a.f1cap", "b.f1cap"):
            write_capture(self.runtime.captures / name, [session_packet()])
        items = self.items()
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        request_id = uuid.uuid4().hex
        with self.blocking_inspect(entered, release):
            first = self.verify(items["a.f1cap"]["id"], request_id)
            self.assertEqual(first.status_code, 202)
            job = first.json["data"]["job"]
            self.assertTrue(entered.wait(5))
            again = self.verify(items["a.f1cap"]["id"], request_id)
            self.assertEqual(again.json["data"]["job"]["id"], job["id"])
            self.assertEqual(self.verify(items["b.f1cap"]["id"], request_id).status_code, 409)
            busy = self.verify(items["b.f1cap"]["id"])
            self.assertEqual(busy.status_code, 409)
            self.assertIn("being verified", busy.json["error"]["message"])
            self.assertEqual(self.post("/api/app/v1/record", {"request_id": uuid.uuid4().hex}).status_code, 409)
            listing = self.client.get("/api/app/v1/captures").json["data"]
            self.assertEqual(listing["job"]["id"], job["id"])
            self.assertEqual({item["basename"]: item["integrity"] for item in listing["captures"]}["a.f1cap"], "verifying")
            polled = self.client.get(f"/api/app/v1/jobs/{job['id']}").json["data"]["job"]
            self.assertEqual((polled["state"], polled["stage"]), ("verifying", "Checking records and checksums"))
            self.assertNotIn("percent", json.dumps(polled))
            stopped = self.post(f"/api/app/v1/jobs/{job['id']}/stop", {})
            self.assertEqual(stopped.json["data"]["job"]["state"], "stopping")
            release.set()
            final = self.finished(job["id"])
        self.assertEqual(final["state"], "cancelled")
        self.assertEqual(rows(self.runtime.database, "SELECT COUNT(*) FROM capture_verifications"), [(0,)])
        self.assertEqual(self.items()["a.f1cap"]["integrity"], "unverified")
        # Retrying a finished request returns the same finished operation.
        self.assertEqual(self.verify(items["a.f1cap"]["id"], request_id).json["data"]["job"]["id"], job["id"])

    def test_cancel_after_successful_scan_still_wins_over_publication(self):
        write_capture(self.runtime.captures / "a.f1cap", [session_packet()])
        capture_id = self.items()["a.f1cap"]["id"]
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        with self.blocking_inspect(entered, release, finish_first=True):
            job = self.verify(capture_id).json["data"]["job"]
            self.assertTrue(entered.wait(5))
            self.post(f"/api/app/v1/jobs/{job['id']}/stop", {})
            release.set()
            self.assertEqual(self.finished(job["id"])["state"], "cancelled")
        self.assertEqual(rows(self.runtime.database, "SELECT COUNT(*) FROM capture_verifications"), [(0,)])

    def test_external_lease_holder_returns_busy(self):
        write_capture(self.runtime.captures / "a.f1cap", [session_packet()])
        capture_id = self.items()["a.f1cap"]["id"]
        lease = FileLease(self.runtime.operation_lock)
        try:
            self.assertEqual(self.verify(capture_id).status_code, 409)
        finally:
            lease.close()
        self.assertEqual(self.verified(capture_id)["state"], "completed")

    def test_close_cancels_running_verification_without_storing(self):
        write_capture(self.runtime.captures / "a.f1cap", [session_packet()])
        capture_id = self.items()["a.f1cap"]["id"]
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        with self.blocking_inspect(entered, release):
            job = self.verify(capture_id).json["data"]["job"]
            self.assertTrue(entered.wait(5))
            threading.Timer(0.2, release.set).start()
            self.runtime.close()
        self.open()
        self.assertEqual(self.client.get(f"/api/app/v1/jobs/{job['id']}").json["data"]["job"]["state"], "cancelled")
        self.assertEqual(rows(self.runtime.database, "SELECT COUNT(*) FROM capture_verifications"), [(0,)])

    def test_active_recording_is_excluded_and_never_inspected(self):
        with patch.object(app_inventory, "inspect_capture", side_effect=AssertionError("inspected")) as spy:
            job = self.post("/api/app/v1/record", {"request_id": uuid.uuid4().hex}).json["data"]["job"]
            wait_for(lambda: self.runtime.status()["listening"])
            self.assertTrue(bound(self.port))
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                for payload in (make_packet(2), make_packet(6)):
                    udp.sendto(payload, ("127.0.0.1", self.port))
            wait_for(lambda: self.runtime.status()["records_written"] >= 2)
            item = self.items()[job["filename"]]
            self.assertEqual((item["integrity"], item["can_verify"], item["size_bytes"]), ("recording", False, None))
            result = self.verify(item["id"])
            self.assertEqual(result.status_code, 409)
            self.assertIn("still being written", result.json["error"]["message"])
            self.post(f"/api/app/v1/jobs/{job['id']}/stop", {})
            wait_for(lambda: self.runtime.status()["state"] in TERMINAL)
            spy.assert_not_called()
        self.assertEqual(self.items()[job["filename"]]["integrity"], "unverified")
        self.assertEqual(self.verified(item["id"])["state"], "completed")

    def test_unsafe_names_and_symlinks_are_rejected(self):
        real = write_capture(self.root / "outside.f1cap", [session_packet()])
        (self.runtime.captures / "link.f1cap").symlink_to(real)
        (self.runtime.captures / "notes.txt").write_text("x")
        (self.runtime.captures / "dir.f1cap").mkdir()
        self.assertEqual(self.items(), {})
        # A registered file later replaced by a symlink is not followed.
        path = write_capture(self.runtime.captures / "swap.f1cap", [session_packet()])
        capture_id = self.items()["swap.f1cap"]["id"]
        path.unlink()
        path.symlink_to(real)
        job = self.verified(capture_id)
        self.assertEqual(job["state"], "error")
        # A tampered registry basename never escapes the managed root.
        with closing(sqlite3.connect(self.runtime.database)) as db, db:
            db.execute("UPDATE captures SET basename='../outside.f1cap' WHERE id=?", (capture_id,))
        result = self.verify(capture_id)
        self.assertEqual(result.status_code, 404)
        self.assertEqual(rows(self.runtime.database, "SELECT COUNT(*) FROM capture_verifications"), [(0,)])

    def test_guards_reject_foreign_origin_host_and_missing_token(self):
        write_capture(self.runtime.captures / "a.f1cap", [session_packet()])
        capture_id = self.items()["a.f1cap"]["id"]
        paths = {f"/api/app/v1/captures/{capture_id}/verify": {"request_id": uuid.uuid4().hex},
                 f"/api/app/v1/captures/{capture_id}/name": {"display_name": "x"},
                 f"/api/app/v1/captures/{capture_id}/archive": {"archived": True}}
        for path, payload in paths.items():
            for headers in ({}, {"Origin": "http://localhost"}, {"Origin": "http://evil.invalid", "X-CSRF-Token": self.token},
                            {"Origin": "null", "X-CSRF-Token": self.token}, {"Origin": "http://localhost", "X-CSRF-Token": "wrong"}):
                with self.subTest(path=path, headers=headers):
                    self.assertEqual(self.client.post(path, headers=headers, json=payload).status_code, 403)
            foreign = self.client.post(path, headers={**self.headers, "Host": "evil.invalid"}, json=payload)
            self.assertEqual(foreign.status_code, 400)
        self.assertEqual(self.client.get("/api/app/v1/captures", headers={"Host": "evil.invalid"}).status_code, 400)
        item = self.items()["a.f1cap"]
        self.assertEqual((item["display_name"], item["archived"], item["integrity"]), (None, False, "unverified"))
        # The existing library API stays read-only.
        self.assertEqual(self.client.post("/api/v1/sessions", headers=self.headers, json={}).status_code, 405)


if __name__ == "__main__":
    unittest.main()
