"""Settings: persisted UDP port, LAN address, storage summary and verified index rebuild."""

import hashlib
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

from f1_telemetry import app_settings, library
from f1_telemetry.app_analysis import bundle_root
from f1_telemetry.app_runtime import SETTINGS_FILENAME, TERMINAL, RecordingRuntime
from f1_telemetry.bundle import verify_bundle
from f1_telemetry.capture_format import CaptureWriter
from tests.test_app_runtime import bound, free_port, wait_for
from tests.test_library import write_fixture


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def indexed(database):
    with closing(sqlite3.connect(database)) as db:
        return sorted(row[0] for row in db.execute("SELECT bundle_id FROM bundles"))


class PortSettingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def open(self, **options):
        runtime = RecordingRuntime(self.root, **options)
        self.addCleanup(runtime.close)
        return runtime

    def test_default_save_and_restart_persistence(self):
        runtime = self.open()
        self.assertEqual((runtime.udp_port, runtime.udp_port_override), (20777, False))
        self.assertFalse((self.root / "app" / SETTINGS_FILENAME).exists())
        self.assertEqual(runtime.set_udp_port(20800), 20800)
        self.assertEqual(runtime.udp_port, 20800)
        saved = json.loads((self.root / "app" / SETTINGS_FILENAME).read_text())
        self.assertEqual(saved, {"schema_version": 1, "udp_port": 20800})
        self.assertEqual([p.name for p in (self.root / "app").iterdir() if p.name.endswith(".tmp")], [])
        runtime.close()
        self.assertEqual(self.open().udp_port, 20800)

    def test_invalid_ports_are_refused_and_previous_value_kept(self):
        runtime = self.open()
        runtime.set_udp_port(20900)
        before = (self.root / "app" / SETTINGS_FILENAME).read_bytes()
        for value in (0, 65536, -1, "20777", "abc", 1.5, 20777.0, True, None, [20777]):
            with self.subTest(value=value):
                with self.assertRaises(Exception) as caught:
                    runtime.set_udp_port(value)
                self.assertEqual(getattr(caught.exception, "status", None), 400)
                self.assertEqual(runtime.udp_port, 20900)
        self.assertEqual((self.root / "app" / SETTINGS_FILENAME).read_bytes(), before)
        for value in (1, 65535):
            self.assertEqual(runtime.set_udp_port(value), value)

    def test_explicit_startup_port_overrides_for_this_run_only(self):
        first = self.open()
        first.set_udp_port(21000)
        first.close()
        override = self.open(udp_port=21001)
        self.assertEqual((override.udp_port, override.udp_port_override), (21001, True))
        self.assertEqual(json.loads((self.root / "app" / SETTINGS_FILENAME).read_text())["udp_port"], 21000)
        override.close()
        self.assertEqual(self.open().udp_port, 21000)

    def test_unreadable_or_unsupported_settings_fall_back_to_default_with_warning(self):
        (self.root / "app").mkdir(parents=True)
        for content in (b"{", b'{"schema_version": 1, "udp_port": 0}', b'{"schema_version": 2, "udp_port": 20800}', b"[]"):
            with self.subTest(content=content):
                (self.root / "app" / SETTINGS_FILENAME).write_bytes(content)
                runtime = self.open()
                self.assertEqual(runtime.udp_port, 20777)
                self.assertIn("could not be read", runtime.settings_warning)
                runtime.set_udp_port(20800)
                self.assertIsNone(runtime.settings_warning)
                runtime.close()
        self.assertEqual(self.open().udp_port, 20800)

    def test_symlinked_settings_file_is_refused(self):
        (self.root / "app").mkdir(parents=True)
        (self.root / "elsewhere.json").write_text('{"schema_version": 1, "udp_port": 20800}')
        (self.root / "app" / SETTINGS_FILENAME).symlink_to(self.root / "elsewhere.json")
        with self.assertRaises(Exception):
            self.open()

    def test_port_change_applies_to_next_operation_never_the_running_one(self):
        first, second = free_port(), free_port()
        runtime = self.open(udp_port=first, connection_timeout=5)
        job = runtime.start("probe", uuid.uuid4().hex)
        wait_for(lambda: runtime.status(job["id"])["listening"])
        runtime.set_udp_port(second)
        self.assertEqual(runtime.status(job["id"])["udp_port"], first)
        self.assertTrue(bound(first))
        self.assertFalse(bound(second))
        runtime.stop(job["id"])
        wait_for(lambda: runtime.status(job["id"])["state"] in TERMINAL)
        self.assertEqual(runtime.status(job["id"])["udp_port"], first)
        following = runtime.start("probe", uuid.uuid4().hex)
        self.assertEqual(following["udp_port"], second)
        wait_for(lambda: runtime.status(following["id"])["listening"])
        self.assertTrue(bound(second))
        runtime.stop(following["id"])
        wait_for(lambda: runtime.status(following["id"])["state"] in TERMINAL)


class LanAddressTests(unittest.TestCase):
    class FakeSocket:
        address = "192.168.1.20"
        calls = []

        def __init__(self, *args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def connect(self, target):
            self.calls.append(("connect", target))
            if self.address is None:
                raise OSError("network unreachable")

        def getsockname(self):
            return (self.address, 50000)

        def __getattr__(self, name):  # sendto/send would be an external request
            raise AssertionError(f"unexpected socket call {name}")

    def lookup(self, address):
        self.FakeSocket.address = address
        self.FakeSocket.calls = []
        with patch.object(app_settings.socket, "socket", self.FakeSocket):
            return app_settings.lan_address()

    def test_private_route_address_only_without_sending(self):
        self.assertEqual(self.lookup("192.168.1.20"), "192.168.1.20")
        self.assertEqual(self.FakeSocket.calls, [("connect", ("192.0.2.1", 9))])
        self.assertEqual(self.lookup("10.0.0.7"), "10.0.0.7")
        for address in (None, "8.8.8.8", "127.0.0.1", "169.254.3.4", "0.0.0.0"):
            with self.subTest(address=address):
                self.assertIsNone(self.lookup(address))

    def test_real_lookup_is_private_or_unknown(self):
        value = app_settings.lan_address()
        self.assertTrue(value is None or re.fullmatch(r"\d+\.\d+\.\d+\.\d+", value))


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class SettingsApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.port = free_port()
        self.fixtures = self.root / "fixtures"
        self.open()

    def open(self, **options):
        from f1_telemetry.local_app import create_app
        self.runtime = RecordingRuntime(self.root / "data", **({"udp_port": self.port} | options))
        self.addCleanup(self.runtime.close)
        self.client = create_app(self.runtime).test_client()
        page = self.client.get("/settings")
        self.assertEqual(page.status_code, 200)
        self.token = re.search(r'name="csrf-token" content="([^"]+)"', page.text)[1]
        self.headers = {"Origin": "http://localhost", "X-CSRF-Token": self.token}

    def restart(self, **options):
        self.runtime.close()
        self.open(**options)

    def post(self, path, payload):
        return self.client.post(path, headers=self.headers, json=payload)

    def settings(self):
        result = self.client.get("/api/app/v1/settings")
        self.assertEqual(result.status_code, 200, result.text)
        return result.json["data"]

    def job(self, job_id):
        return self.client.get(f"/api/app/v1/jobs/{job_id}").json["data"]["job"]

    def rebuild(self, request_id=None):
        return self.post("/api/app/v1/index/rebuild", {"request_id": request_id or uuid.uuid4().hex})

    def finished_rebuild(self):
        result = self.rebuild()
        self.assertIn(result.status_code, (200, 202), result.text)
        job_id = result.json["data"]["job"]["id"]
        return wait_for(lambda: (job := self.job(job_id))["state"] in TERMINAL and job, timeout=20)

    def fixture(self, name, folder=None):
        """A distinct verified result: each comes from its own capture identity."""
        self.created = getattr(self, "created", 1000) + 1
        directory = (folder or self.fixtures) / f"source-{name}"
        directory.mkdir(parents=True)
        with CaptureWriter(directory / "sample.f1cap", created_unix_ns=self.created):
            pass
        return write_fixture(directory, name)

    def result(self, name):
        """A verified analysis result in the managed folder."""
        source = self.fixture(name)
        target = bundle_root(self.runtime) / name
        target.parent.mkdir(exist_ok=True)
        shutil.copytree(source, target)
        return verify_bundle(target).bundle_id

    def scratch(self):
        return [p.name for p in self.runtime.library_database.parent.iterdir() if p.name.startswith(".library-")
                and p.is_dir()]

    # -- port API -----------------------------------------------------------

    def test_port_api_validates_persists_and_survives_restart(self):
        self.restart(udp_port=None)
        self.assertEqual(self.settings()["udp_port"], 20777)
        for value in (0, 65536, -5, "abc", "20800", 20800.5, True, None):
            with self.subTest(value=value):
                result = self.post("/api/app/v1/settings/udp-port", {"udp_port": value})
                self.assertEqual(result.status_code, 400)
                self.assertIn("1 to 65535", result.json["error"]["message"])
        self.assertEqual(self.post("/api/app/v1/settings/udp-port", {"udp_port": 20800, "path": "/tmp"}).status_code, 400)
        self.assertEqual(self.settings()["udp_port"], 20777)
        saved = self.post("/api/app/v1/settings/udp-port", {"udp_port": 20800})
        self.assertEqual((saved.status_code, saved.json["data"]["udp_port"]), (200, 20800))
        self.assertIn(">20800<", self.client.get("/settings").text)
        self.restart(udp_port=None)
        self.assertEqual(self.settings()["udp_port"], 20800)
        self.assertIn('value="20800"', self.client.get("/").text + self.client.get("/settings").text)

    def test_mutations_require_origin_and_token(self):
        for path, payload in (("/api/app/v1/settings/udp-port", {"udp_port": 20800}),
                              ("/api/app/v1/index/rebuild", {"request_id": uuid.uuid4().hex})):
            for headers in ({}, {"Origin": "http://evil.invalid", "X-CSRF-Token": self.token},
                            {"Origin": "http://localhost", "X-CSRF-Token": "wrong"}):
                with self.subTest(path=path, headers=headers):
                    self.assertEqual(self.client.post(path, headers=headers, json=payload).status_code, 403)
        self.assertEqual(self.settings()["udp_port"], self.port)
        self.assertIsNone(self.settings()["rebuild"])

    def test_page_shows_checklist_with_lan_address_or_how_to_find_it(self):
        with patch.object(app_settings, "lan_address", return_value="192.168.1.20"):
            page = self.client.get("/settings").text
        for text in ("UDP Telemetry", "UDP Broadcast Mode", "UDP IP Address", "UDP Format", "2025",
                     "UDP Send Rate", "192.168.1.20", f">{self.port}<"):
            self.assertIn(text, page)
        with patch.object(app_settings, "lan_address", return_value=None):
            page = self.client.get("/settings").text
        self.assertIn('id="lan-address">Unknown', page)
        self.assertIn("System Settings", page)

    # -- storage --------------------------------------------------------------

    def test_empty_roots_and_counts(self):
        storage = {item["key"]: item for item in self.settings()["storage"]}
        self.assertEqual(list(storage), ["recordings", "results", "index", "state"])
        self.assertEqual((storage["recordings"]["state"], storage["recordings"]["items"]), ("empty", 0))
        self.assertEqual(storage["results"]["state"], "empty")
        self.assertNotIn(str(self.root), json.dumps(storage))
        (self.runtime.captures / "a.f1cap").write_bytes(b"x" * 10)
        (self.runtime.captures / "notes.txt").write_bytes(b"y" * 5)
        self.result("one")
        storage = {item["key"]: item for item in self.settings()["storage"]}
        self.assertEqual((storage["recordings"]["items"], storage["recordings"]["size_bytes"]), (1, 15))
        self.assertEqual((storage["results"]["items"], storage["results"]["state"]), (1, "ok"))
        self.assertGreater(storage["state"]["size_bytes"], 0)

    @unittest.skipIf(os.geteuid() == 0, "permissions do not restrict root")
    def test_unreadable_roots_are_reported_not_fatal(self):
        self.result("one")
        nested = bundle_root(self.runtime) / "one"
        self.runtime.captures.chmod(0o000)
        nested.chmod(0o000)
        self.addCleanup(self.runtime.captures.chmod, 0o700)
        self.addCleanup(nested.chmod, 0o700)
        storage = {item["key"]: item for item in self.settings()["storage"]}
        self.assertEqual(storage["recordings"]["state"], "unreadable")
        self.assertEqual(storage["results"]["state"], "incomplete")
        page = self.client.get("/settings")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Can’t be read", page.text)

    # -- rebuild ----------------------------------------------------------------

    def test_rebuild_success_from_managed_results_and_duplicate_request(self):
        first, second = self.result("one"), self.result("two")
        request_id = uuid.uuid4().hex
        result = self.rebuild(request_id)
        self.assertIn(result.status_code, (200, 202), result.text)
        job = result.json["data"]["job"]
        self.assertEqual(job["kind"], "rebuild_index")
        self.assertEqual(self.rebuild(request_id).json["data"]["job"]["id"], job["id"])
        final = wait_for(lambda: (value := self.job(job["id"]))["state"] in TERMINAL and value, timeout=20)
        self.assertEqual(final["state"], "completed", final["message"])
        self.assertIn("2 saved results verified, 2 indexed", final["message"])
        self.assertEqual(final["outcome"], {"results": 2, "indexed": 2, "dropped": 0})
        self.assertEqual(indexed(self.runtime.library_database), sorted({first, second}))
        self.assertEqual(library.verify_library(self.runtime.library_database), 2)
        self.assertEqual(self.scratch(), [])
        self.assertNotIn("percent", json.dumps(final))
        # The same request ID after completion still names the same operation.
        self.assertEqual(self.rebuild(request_id).json["data"]["job"]["id"], job["id"])
        self.assertEqual(self.settings()["rebuild"]["id"], job["id"])
        self.restart()
        self.assertEqual(self.settings()["rebuild"]["id"], job["id"])
        self.assertIn('data-job-state="completed"', self.client.get("/settings").text)

    def test_rebuild_keeps_external_results_and_drops_vanished_ones(self):
        managed = self.result("one")
        kept = self.fixture("kept")
        gone = self.fixture("gone", self.root / "gone")
        library.import_bundles(self.runtime.library_database, [kept, gone])
        shutil.rmtree(gone)
        final = self.finished_rebuild()
        self.assertEqual(final["state"], "completed", final["message"])
        self.assertIn("1 previously indexed result no longer on disk was removed", final["message"])
        self.assertEqual(indexed(self.runtime.library_database), sorted({managed, verify_bundle(kept).bundle_id}))

    def test_import_finishing_while_rebuild_waits_for_the_writer_lock_is_kept(self):
        managed = self.result("one")
        external = self.fixture("cli")
        database = self.runtime.library_database
        lock = library._writer_lock(database)
        lock.__enter__()
        try:
            result = self.rebuild()
            self.assertEqual(result.status_code, 202, result.text)
            job_id = result.json["data"]["job"]["id"]
            time.sleep(0.3)
            self.assertEqual(self.job(job_id)["stage"], "Finding saved results")
            # A CLI import that holds the writer lock and commits while the rebuild waits.
            library._import_bundles(database, [external])
        finally:
            lock.__exit__(None, None, None)
        final = wait_for(lambda: (value := self.job(job_id))["state"] in TERMINAL and value, timeout=20)
        self.assertEqual(final["state"], "completed", final["message"])
        self.assertEqual(indexed(database), sorted({managed, verify_bundle(external).bundle_id}))

    def test_empty_roots_rebuild_to_an_empty_verified_index(self):
        final = self.finished_rebuild()
        self.assertEqual(final["state"], "completed", final["message"])
        self.assertIn("index is empty", final["message"])
        self.assertEqual(indexed(self.runtime.library_database), [])
        self.assertEqual(library.verify_library(self.runtime.library_database), 0)

    def test_failed_verification_preserves_the_previous_index(self):
        good = self.result("one")
        self.assertEqual(self.finished_rebuild()["state"], "completed")
        before = digest(self.runtime.library_database)
        self.result("two")
        damaged = bundle_root(self.runtime) / "two" / "analysis.json"
        damaged.write_bytes(damaged.read_bytes() + b" ")
        final = self.finished_rebuild()
        self.assertEqual(final["state"], "failed")
        self.assertIn("previous session index was kept", final["message"])
        self.assertIn("“analysis/two”", final["message"])
        self.assertNotIn(str(self.root), final["message"])
        self.assertEqual(digest(self.runtime.library_database), before)
        self.assertEqual(indexed(self.runtime.library_database), [good])
        self.assertEqual(self.scratch(), [])

    @unittest.skipIf(os.geteuid() == 0, "permissions do not restrict root")
    def test_unreadable_results_folder_fails_and_preserves_the_index(self):
        self.result("one")
        self.assertEqual(self.finished_rebuild()["state"], "completed")
        before = digest(self.runtime.library_database)
        root = bundle_root(self.runtime)
        root.chmod(0o000)
        self.addCleanup(root.chmod, 0o700)
        final = self.finished_rebuild()
        self.assertEqual(final["state"], "failed")
        self.assertIn("permissions", final["message"])
        self.assertEqual(digest(self.runtime.library_database), before)

    def test_corrupt_previous_index_is_replaced_by_a_verified_rebuild(self):
        good = self.result("one")
        self.runtime.library_database.write_bytes(b"not a database")
        final = self.finished_rebuild()
        self.assertEqual(final["state"], "completed", final["message"])
        self.assertIn("previous index could not be read", final["message"])
        self.assertEqual(indexed(self.runtime.library_database), [good])

    def held_rebuild(self):
        """A rebuild paused inside its first result import."""
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        original = library._import_bundles

        def paused(database, roots):
            entered.set()
            release.wait(10)
            return original(database, roots)

        patcher = patch.object(library, "_import_bundles", paused)
        patcher.start()
        self.addCleanup(patcher.stop)
        result = self.rebuild()
        self.assertEqual(result.status_code, 202, result.text)
        self.assertTrue(entered.wait(5))
        return result.json["data"]["job"], release

    def test_cancel_preserves_previous_index_and_status_is_refresh_safe(self):
        good = self.result("one")
        self.assertEqual(self.finished_rebuild()["state"], "completed")
        before = digest(self.runtime.library_database)
        self.result("two")
        job, release = self.held_rebuild()
        running = self.job(job["id"])
        self.assertEqual((running["state"], running["stage"]), ("rebuilding", "Verifying and indexing results"))
        self.assertEqual(running["results_total"], 2)
        self.assertGreaterEqual(running["elapsed_seconds"], 0)
        # A refresh shows the running job; reading never cancels it.
        self.assertEqual(self.settings()["rebuild"]["id"], job["id"])
        self.assertIn(f'data-job-id="{job["id"]}" data-job-state="rebuilding"', self.client.get("/settings").text)
        stopping = self.client.post(f"/api/app/v1/jobs/{job['id']}/stop", headers=self.headers, json={})
        self.assertEqual(stopping.status_code, 202)
        release.set()
        final = wait_for(lambda: (value := self.job(job["id"]))["state"] in TERMINAL and value, timeout=10)
        self.assertEqual(final["state"], "cancelled")
        self.assertIn("Nothing from this run was saved", final["message"])
        self.assertEqual(digest(self.runtime.library_database), before)
        self.assertEqual(indexed(self.runtime.library_database), [good])
        self.assertEqual(self.scratch(), [])

    def test_rebuild_is_exclusive_with_recording_and_analysis(self):
        recording = self.post("/api/app/v1/probe", {"request_id": uuid.uuid4().hex})
        self.assertEqual(recording.status_code, 202, recording.text)
        busy = self.rebuild()
        self.assertEqual(busy.status_code, 409)
        self.client.post(f"/api/app/v1/jobs/{recording.json['data']['job']['id']}/stop", headers=self.headers, json={})
        wait_for(lambda: self.runtime.status()["state"] in TERMINAL)
        # Another background operation (as analysis uses) also blocks the rebuild.
        release = threading.Event()
        self.addCleanup(release.set)

        def analysing(job, stop, update):
            release.wait(10)
            return "failed", "Test analysis stopped.", None

        analysis = self.runtime.start_background("analyze", uuid.uuid4().hex, None, {"state": "analysing"}, analysing)
        self.assertEqual(self.rebuild().status_code, 409)
        release.set()
        wait_for(lambda: self.runtime.background_status() is None)
        self.assertEqual(self.job(analysis["id"])["state"], "failed")
        # And a running rebuild blocks recording and analysis.
        self.result("one")
        job, release_rebuild = self.held_rebuild()
        self.assertEqual(self.post("/api/app/v1/record", {"request_id": uuid.uuid4().hex}).status_code, 409)
        with self.assertRaises(Exception) as caught:
            self.runtime.start_background("analyze", uuid.uuid4().hex, None, {"state": "analysing"}, analysing)
        self.assertEqual(caught.exception.status, 409)
        # Changing the port is allowed and applies to the next operation.
        self.assertEqual(self.post("/api/app/v1/settings/udp-port", {"udp_port": 20801}).status_code, 200)
        release_rebuild.set()
        self.assertEqual(wait_for(lambda: (value := self.job(job["id"]))["state"] in TERMINAL and value)["state"],
                         "completed")

    def test_invalid_rebuild_requests(self):
        for raw in ('{}', '{"request_id": "x"}', '{"request_id": null}',
                    '{"request_id": "' + uuid.uuid4().hex + '", "root": "/tmp"}'):
            result = self.client.post("/api/app/v1/index/rebuild", headers=self.headers, data=raw,
                                      content_type="application/json")
            self.assertEqual(result.status_code, 400, raw)
        self.assertIsNone(self.settings()["rebuild"])


if __name__ == "__main__":
    unittest.main()
