"""Real Chromium checks of the shared app shell with production loopback UDP receivers."""

import json
import re
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

from f1_telemetry.app_runtime import RecordingRuntime
from f1_telemetry.bundle import verify_bundle
from f1_telemetry.capture_format import iter_capture
from f1_telemetry.library import import_bundles
from f1_telemetry.local_app import create_app
from tests.test_app_runtime import bound, free_port, wait_for
from tests.test_capture import make_packet
from tests.test_library import write_fixture

SIZES = ((1440, 900), (1280, 800), (390, 844))
LONG_TRACK = "Autódromo Internacional del Circuito de Prueba Extremadamente Largo Para Comprobar Ajustes " * 2


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


def fake_status(job):
    return json.dumps({"schema_version": 1, "data": {"job": job}})


def serve_status(job):
    body = fake_status(job)
    return lambda route: route.fulfill(status=200, content_type="application/json", body=body)


class ShellBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.udp_port = free_port()
        self.servers = []
        self.start_app()
        self.addCleanup(self.stop_app)
        bundle = write_fixture(self.root / "fixtures", "bundle")
        import_bundles(self.runtime.library_database, [bundle])
        self.bundle_id = verify_bundle(bundle).bundle_id
        self.errors, self.external = [], []
        self.streaming = threading.Event()
        self.addCleanup(self.streaming.clear)

    def start_app(self, port=0):
        self.runtime = RecordingRuntime(self.root / "data", udp_port=self.udp_port, connection_timeout=5)
        self.server = make_server("127.0.0.1", port, create_app(self.runtime), threaded=True, request_handler=QuietHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def stop_app(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        self.runtime.close()

    def page(self, width=1440, height=900, **options):
        context = self.browser.new_context(viewport={"width": width, "height": height}, **options)
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("console", lambda message: self.errors.append(message.text) if message.type == "error" else None)
        page.on("request", lambda request: self.external.append(request.url)
                if not request.url.startswith("http://127.0.0.1:") else None)
        return page

    def stream(self):
        self.streaming.set()

        def run():
            # The job may not exist yet: the click that starts it is asynchronous.
            wait_for(lambda: (job := self.runtime.status()) and job["listening"])
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                while self.streaming.is_set():
                    for packet_id in (2, 6, 0):
                        udp.sendto(make_packet(packet_id, suffix=b"\0" * 64), ("127.0.0.1", self.udp_port))
                    time.sleep(0.02)
        threading.Thread(target=run, daemon=True).start()

    def nav(self, page, label):
        page.get_by_role("navigation", name="Primary").get_by_role("link", name=label, exact=True).click()
        expect(page.get_by_role("navigation", name="Primary").locator('[aria-current="page"]')).to_have_text(label)

    def expect_strip_recording(self, page):
        strip = page.get_by_role("complementary", name="Recording status")
        expect(strip.locator("#board-plate")).to_have_text("Rec")
        expect(strip.locator("#board-label")).to_have_text("Recording")
        expect(strip).to_have_attribute("data-state", "recording")

    def assert_clean(self):
        self.assertEqual([error for error in self.errors if "Failed to load resource" not in error], [])
        self.assertEqual(self.external, [])

    def test_recording_continues_across_every_section_and_details_then_stops(self):
        page = self.page()
        page.goto(self.base)
        page.get_by_role("button", name="Start recording").focus()
        page.keyboard.press("Enter")
        self.stream()
        expect(page.get_by_role("status")).to_have_text("Recording", timeout=8000)
        self.assertTrue(bound(self.udp_port))
        job = self.runtime.status()
        for label in ("Sessions", "Analysis", "Settings"):
            self.nav(page, label)
            self.expect_strip_recording(page)
        self.nav(page, "Sessions")
        page.get_by_role("link", name="Test Circuit").click()
        self.expect_strip_recording(page)
        page.get_by_role("link", name="Lap 1", exact=True).click()
        self.expect_strip_recording(page)
        page.get_by_role("link", name="Back to session").click()
        page.get_by_role("link", name="Open standalone report").click()
        self.expect_strip_recording(page)
        expect(page.frame_locator('iframe[title="Driver analysis report"]').locator("body")).not_to_be_empty()
        page.go_back()
        page.go_back()
        self.expect_strip_recording(page)
        page.get_by_role("complementary", name="Recording status").get_by_role("link", name="Open recording").click()
        expect(page.get_by_role("status")).to_have_text("Recording")
        current = self.runtime.status()
        self.assertEqual((current["id"], current["state"]), (job["id"], "recording"))
        self.assertGreater(current["records_written"], job["records_written"])
        self.streaming.clear()
        page.get_by_role("button", name="Stop", exact=True).focus()
        page.keyboard.press("Enter")
        expect(page.get_by_role("status")).to_have_text("Recording saved", timeout=8000)
        expect(page.locator("#record-plate")).to_have_text("Saved")
        final = self.runtime.status()
        records = list(iter_capture(self.runtime.captures / final["filename"]))
        self.assertEqual(len(records), final["records_written"])
        self.nav(page, "Sessions")
        strip = page.get_by_role("complementary", name="Recording status")
        expect(strip.locator("#board-plate")).to_have_text("Ready")
        expect(strip.locator("#board-meta")).to_contain_text("Last: Recording saved · started")
        self.assert_clean()

    def test_stale_input_shows_on_every_page_without_ending_recording(self):
        page = self.page(390, 844)
        page.goto(self.base)
        page.get_by_role("button", name="Start recording").click()
        self.stream()
        expect(page.get_by_role("status")).to_have_text("Recording", timeout=8000)
        self.assertTrue(bound(self.udp_port))
        self.streaming.clear()
        self.nav(page, "Analysis")
        strip = page.get_by_role("complementary", name="Recording status")
        expect(strip).to_have_attribute("data-stale", "", timeout=8000)
        expect(strip.locator("#board-meta")).to_contain_text("No recent telemetry — still recording")
        expect(strip.locator("#board-plate")).to_have_text("Rec")
        self.assertEqual(self.runtime.status()["state"], "recording")
        self.nav(page, "Record")
        expect(page.locator("#record-board")).to_have_attribute("data-stale", "")
        page.get_by_role("button", name="Stop", exact=True).click()
        expect(page.get_by_role("status")).to_have_text("Recording saved", timeout=8000)
        self.assert_clean()

    def test_mobile_status_keeps_the_last_connection_check_outcome(self):
        self.runtime.connection_timeout = 2
        page = self.page(390, 844, is_mobile=True, has_touch=True)
        page.goto(self.base)
        page.get_by_role("button", name="Check connection").tap()
        expect(page.locator("#record-board")).to_have_attribute("data-state", "waiting")
        self.nav(page, "Sessions")
        meta = page.locator("#board-meta")
        expect(meta).to_contain_text("Last: Connection timed out")
        expect(meta).to_be_visible()
        page.reload()
        expect(meta).to_contain_text("Last: Connection timed out")
        expect(meta).to_be_visible()
        self.assert_clean()

    def test_navigation_keyboard_skip_link_and_focus(self):
        page = self.page(1280, 800)
        page.goto(self.base + "/sessions")
        page.keyboard.press("Tab")
        skip = page.get_by_role("link", name="Skip to content")
        expect(skip).to_be_focused()
        expect(skip).to_be_in_viewport()
        page.keyboard.press("Enter")
        self.assertEqual(page.evaluate("document.activeElement.id"), "main")
        page.goto(self.base + "/sessions")
        for _ in range(3):
            page.keyboard.press("Tab")
        record = page.get_by_role("navigation", name="Primary").get_by_role("link", name="Record")
        expect(record).to_be_focused()
        self.assertEqual(record.evaluate("element => getComputedStyle(element).outlineStyle"), "solid")
        page.keyboard.press("Tab")
        page.keyboard.press("Tab")
        page.keyboard.press("Enter")
        expect(page).to_have_url(self.base + "/analysis")
        expect(page.locator('[aria-current="page"]')).to_have_text("Analysis")
        expect(page.get_by_role("heading", name="Analysed recordings")).to_be_visible()
        self.assertEqual(page.locator("main :is(button, form, input, select):visible").count(), 0)
        self.assert_clean()

    def test_status_poller_survives_errors_missing_elements_and_server_restart(self):
        page = self.page()
        page.goto(self.base + "/settings")
        strip = page.get_by_role("complementary", name="Recording status")
        expect(strip.locator("#board-plate")).to_have_text("Ready")
        page.route("**/api/app/v1/status", lambda route: route.fulfill(status=500, body="not json"))
        expect(strip).to_have_attribute("data-state", "unreachable")
        expect(strip.locator("#board-plate")).to_have_text("Offline")
        expect(strip.locator("#board-meta")).to_contain_text("cannot confirm it stopped")
        page.unroute("**/api/app/v1/status")
        page.route("**/api/app/v1/status", lambda route: route.fulfill(
            status=503, content_type="application/json",
            body=json.dumps({"schema_version": 1, "error": {"status": 503, "message": "Local operation storage is unavailable."}})))
        expect(strip.locator("#board-plate")).to_have_text("Unknown")
        expect(strip.locator("#board-label")).to_have_text("Recording status unavailable")
        expect(strip.locator("#board-meta")).to_contain_text("may still be running")
        page.unroute("**/api/app/v1/status")
        page.route("**/api/app/v1/status", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=fake_status({"state": "mystery", "kind": "record", "elapsed_seconds": None})))
        expect(strip.locator("#board-label")).to_have_text("Unknown state")
        expect(strip.locator("#board-elapsed")).to_have_text("0:00")
        page.evaluate("for (const id of ['board-meta', 'board-elapsed', 'board-live']) document.getElementById(id).remove()")
        page.unroute("**/api/app/v1/status")
        expect(strip.locator("#board-plate")).to_have_text("Ready")
        expect(strip.locator("#board-label")).to_have_text("No recording in progress")

        record = self.page()
        record.goto(self.base)
        expect(record.get_by_role("button", name="Check connection")).to_be_enabled()
        expect(record.get_by_role("status")).to_have_text("Ready to check connection or record")
        expect(record.locator("#counts")).to_be_hidden()
        expect(record.locator("#request-error")).to_be_hidden()
        record.route("**/api/app/v1/status", lambda route: route.fulfill(
            status=503, content_type="application/json",
            body=json.dumps({"schema_version": 1, "error": {"status": 503, "message": "Local operation storage is unavailable."}})))
        expect(record.get_by_role("status")).to_have_text("Recording status unavailable")
        expect(record.locator("#record-plate")).to_have_text("Unknown")
        expect(record.get_by_role("alert")).to_contain_text("Local operation storage is unavailable. A recording may still be running")
        expect(record.get_by_role("button", name="Start recording")).to_be_disabled()
        record.unroute("**/api/app/v1/status")
        expect(record.get_by_role("button", name="Start recording")).to_be_enabled()
        expect(record.locator("#request-error")).to_be_hidden()
        port = self.server.server_port
        self.stop_app()
        for view in (page, record):
            expect(view.locator("[data-state=unreachable]").first).to_be_visible(timeout=5000)
        expect(record.get_by_role("alert")).to_contain_text("Cannot reach the local app")
        expect(record.get_by_role("button", name="Check connection")).to_be_disabled()
        self.start_app(port)
        expect(page.get_by_role("complementary", name="Recording status").locator("#board-plate")).to_have_text("Ready", timeout=5000)
        expect(record.get_by_role("button", name="Check connection")).to_be_enabled(timeout=5000)
        expect(record.locator("#request-error")).to_have_text("")
        record.get_by_role("button", name="Check connection").click()
        expect(record.get_by_role("alert")).to_have_text("Refresh the app before trying this action again.")
        self.assertIsNone(self.runtime.status())
        self.assertEqual([error for error in self.errors if "Failed to load resource" not in error], [])

    def test_long_values_fit_without_page_overflow_at_three_sizes(self):
        with closing(sqlite3.connect(self.runtime.library_database)) as db, db:
            db.execute("UPDATE sessions SET track_name=?", (LONG_TRACK,))
        bundle_id = self.bundle_id
        # Browser-side rendering of extreme status values; not produced by a real recording.
        long_job = {"id": "a" * 32, "kind": "record", "state": "recording", "receiving_stale": False,
                    "elapsed_seconds": 360000.4, "packets_received": 1234567890, "records_written": 1234567890,
                    "payload_bytes": 987654321012, "filename": None, "udp_port": self.udp_port,
                    "message": "Recording. You can stop safely even when telemetry is silent.", "created": 1_700_000_000}
        saved_job = {**long_job, "state": "saved", "filename": "f" * 32 + ".f1cap", "message": "Recording saved safely."}
        screenshots = os.environ.get("F1_TELEMETRY_SCREENSHOT_DIR")
        for width, height in SIZES:
            page = self.page(width, height)
            for job, paths in ((long_job, ("/", "/sessions", f"/sessions/{bundle_id}", "/analysis", "/settings",
                                           "/experiments", f"/reports/{bundle_id}", "/missing")),
                               (saved_job, ("/",))):
                page.unroute("**/api/app/v1/status")
                page.route("**/api/app/v1/status", serve_status(job))
                for path in paths:
                    with self.subTest(width=width, path=path, state=job["state"]):
                        page.goto(self.base + path)
                        if path == "/":
                            expect(page.locator("#packets")).to_have_text("1,234,567,890")
                            expect(page.locator("#elapsed")).to_have_text("100:00:00")
                            expect(page.locator("#bytes")).to_have_text("987.7 GB")
                        else:
                            expect(page.locator("#board-elapsed")).to_have_text("100:00:00")
                            expect(page.locator("#board-meta")).to_contain_text("1,234,567,890 packets")
                        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
                        self.assertLessEqual(overflow, 0)
                        if screenshots and path in ("/", "/sessions", f"/sessions/{bundle_id}"):
                            name = {"/": "record", "/sessions": "sessions"}.get(path, "session")
                            Path(screenshots).mkdir(parents=True, exist_ok=True)
                            page.screenshot(path=str(Path(screenshots) / f"task03-long-{name}-{job['state']}-{width}.png"), full_page=True)
        self.assert_clean()

    def test_reduced_motion_and_full_app_filter_disclosure(self):
        active = {"id": "b" * 32, "kind": "record", "state": "recording", "receiving_stale": False, "elapsed_seconds": 4,
                  "packets_received": 10, "records_written": 10, "payload_bytes": 100, "filename": None, "udp_port": 1,
                  "message": "Recording.", "created": 1_700_000_000}
        for reduced, animation in (("reduce", "none"), ("no-preference", "rec-pulse")):
            page = self.page(reduced_motion=reduced)
            page.route("**/api/app/v1/status", lambda route: route.fulfill(
                status=200, content_type="application/json", body=fake_status(active)))
            page.goto(self.base + "/sessions")
            dot = page.locator("#board-plate .rec-dot")
            expect(dot).to_have_count(1)
            self.assertEqual(dot.evaluate("element => getComputedStyle(element).animationName"), animation)
            if reduced == "reduce":
                self.assertEqual(page.locator("#status-board").evaluate(
                    "element => getComputedStyle(element).transitionDuration"), "0s")
        page = self.page(390, 844)
        page.goto(self.base + "/sessions")
        panel = page.locator("details.filters-panel")
        expect(panel).not_to_have_attribute("open", "")
        expect(page.get_by_label("Mode")).to_be_hidden()
        page.get_by_text("Filters", exact=True).focus()
        page.keyboard.press("Enter")
        expect(page.get_by_label("Mode")).to_be_visible()
        page.get_by_label("Mode").select_option("race")
        page.get_by_role("button", name="Filter sessions").press("Enter")
        expect(page).to_have_url(re.compile(r"/sessions\?.*\bmode=race\b"))
        expect(panel).to_have_attribute("open", "")
        expect(page.get_by_text("1 active")).to_be_visible()
        expect(page.get_by_text("No sessions match these filters.")).to_be_visible()
        page.get_by_role("link", name="Clear filters").click()
        expect(page.get_by_role("link", name="Test Circuit")).to_be_visible()
        expect(panel).not_to_have_attribute("open", "")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
        self.assert_clean()


if __name__ == "__main__":
    unittest.main()
