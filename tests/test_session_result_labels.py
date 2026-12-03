"""Sessions tells results of one recording apart; concurrent listings register a new file once."""

import re
import shutil
import sqlite3
import tempfile
import threading
import unittest
import uuid
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path

from f1_telemetry.app_inventory import CaptureInventory, result_label
from f1_telemetry.app_runtime import TERMINAL, RecordingRuntime
from f1_telemetry.library import import_bundles
from tests.test_app_inventory import write_capture
from tests.test_app_runtime import free_port, wait_for
from tests.test_capture_inventory import session_packet
from tests.test_library import write_fixture


class RacingConnection:
    """A real app-state connection that runs `between` right after the registry is first read."""

    def __init__(self, connection, between):
        self._connection, self._between = connection, between

    def execute(self, sql, *args):
        cursor = self._connection.execute(sql, *args)
        if sql == "SELECT basename FROM captures" and self._between is not None:
            rows = cursor.fetchall()
            between, self._between = self._between, None
            between()
            return iter(rows)
        return cursor

    def close(self):
        self._connection.close()

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, *exc):
        return self._connection.__exit__(*exc)


class ResultLabelTests(unittest.TestCase):
    def test_labels_name_reference_and_compared_laps(self):
        self.assertEqual(result_label(3, [1, 6]), "Reference lap 3 · laps 1, 6")
        self.assertEqual(result_label(1, [3]), "Reference lap 1 · lap 3")
        self.assertIsNone(result_label(None, []))
        self.assertIsNone(result_label(3, []))


class ConcurrentDiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.runtime = RecordingRuntime(self.root / "data", udp_port=free_port())
        self.addCleanup(self.runtime.close)
        write_capture(self.runtime.captures / "new.f1cap", [session_packet()])
        self.connect = self.runtime._connect

    def registry(self):
        with closing(sqlite3.connect(self.runtime.database)) as db:
            return db.execute("SELECT id, basename FROM captures").fetchall()

    def test_a_listing_that_loses_the_insert_race_returns_the_winning_id(self):
        winner = uuid.uuid4().hex

        def other_listing_commits():
            with closing(sqlite3.connect(self.runtime.database)) as db, db:
                db.execute("INSERT INTO captures (id, basename, state, first_seen) VALUES (?, 'new.f1cap', "
                           "'discovered', 0)", (winner,))

        calls = iter([other_listing_commits])
        self.runtime._connect = lambda: RacingConnection(self.connect(), next(calls, None))
        items = CaptureInventory(self.runtime).list()["captures"]
        self.assertEqual([(item["id"], item["basename"]) for item in items], [(winner, "new.f1cap")])
        self.assertEqual(self.registry(), [(winner, "new.f1cap")])

    def test_two_concurrent_listings_register_one_row_and_agree_on_its_id(self):
        both_read = threading.Barrier(2, timeout=10)
        self.runtime._connect = lambda: RacingConnection(self.connect(), both_read.wait)
        inventory, results, errors = CaptureInventory(self.runtime), [], []

        def listing():
            try:
                results.append([item["id"] for item in inventory.list()["captures"]])
            except Exception as error:  # noqa: BLE001 - reported below
                errors.append(error)

        threads = [threading.Thread(target=listing) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        ((capture_id, _),) = self.registry()
        self.assertEqual(results, [[capture_id], [capture_id]])


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class SessionResultLabelTests(unittest.TestCase):
    def setUp(self):
        from f1_telemetry.local_app import create_app

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.runtime = RecordingRuntime(self.root / "data", udp_port=free_port())
        self.addCleanup(self.runtime.close)
        self.client = create_app(self.runtime).test_client()
        fixtures = self.root / "fixtures"
        import_bundles(self.runtime.library_database,
                       [write_fixture(fixtures, "first", reference=1), write_fixture(fixtures, "third", reference=3)])
        shutil.copy(fixtures / "sample.f1cap", self.runtime.captures / "analysed.f1cap")

    def test_inventory_results_carry_their_stored_laps(self):
        token = re.search(r'name="csrf-token" content="([^"]+)"', self.client.get("/sessions").text)[1]
        (item,) = self.client.get("/api/app/v1/captures").json["data"]["captures"]
        started = self.client.post(f"/api/app/v1/captures/{item['id']}/verify", json={"request_id": uuid.uuid4().hex},
                                   headers={"Origin": "http://localhost", "X-CSRF-Token": token})
        self.assertEqual(started.status_code, 202, started.text)
        job_id = started.json["data"]["job"]["id"]
        wait_for(lambda: self.client.get(f"/api/app/v1/jobs/{job_id}").json["data"]["job"]["state"] in TERMINAL)
        (item,) = self.client.get("/api/app/v1/captures").json["data"]["captures"]
        with closing(sqlite3.connect(self.runtime.library_database)) as db:
            stored = {}
            for bundle_id, reference, lap in db.execute(
                    "SELECT bundle_id, reference_lap, comparison_lap FROM comparisons ORDER BY bundle_id, comparison_lap"):
                stored.setdefault(bundle_id, (reference, []))[1].append(lap)
        self.assertEqual(len(stored), 2)
        self.assertEqual({result["bundle_id"]: (result["reference_lap"], result["comparison_laps"])
                          for result in item["results"]}, stored)
        self.assertEqual(sorted(result["label"] for result in item["results"]),
                         ["Reference lap 1 · laps 3, 5", "Reference lap 3 · laps 1, 5"])

    def test_analysed_list_labels_rows_and_counts_results_and_recordings(self):
        html = self.client.get("/sessions").text
        self.assertIn("2 analysis results from 1 recording in the library.", html)
        notes = re.findall(r'<span class="state-cell__note" id="laps-([0-9a-f]+)">([^<]+)</span>', html)
        self.assertEqual(sorted(label for _, label in notes), ["Reference lap 1 · laps 3, 5", "Reference lap 3 · laps 1, 5"])
        for bundle_id, _ in notes:
            self.assertIn(f'href="/sessions/{bundle_id}" aria-describedby="laps-{bundle_id}"', html)
        filtered = self.client.get("/sessions?track_id=200").text
        self.assertIn("0 analysed sessions in the library match these filters.", filtered)
        self.assertIn("2 analysis results from 1 recording in the library match these filters.",
                      self.client.get("/sessions?algorithm_version=1.1.0").text)


if __name__ == "__main__":
    unittest.main()
