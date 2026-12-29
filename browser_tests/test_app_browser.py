"""Real Chromium recording controls using production local UDP receivers."""

import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

from f1_telemetry.app_runtime import RecordingRuntime
from f1_telemetry.capture_format import iter_capture
from f1_telemetry.bundle import write_bundle_manifest
from f1_telemetry.library import import_bundles
from f1_telemetry.local_app import create_app
from tests.test_app_runtime import bound, free_port, wait_for
from tests.test_capture import make_packet
from tests.test_library import write_fixture


class AppBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        class QuietHandler(WSGIRequestHandler):
            def log_request(self, code="-", size="-"):
                pass
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.udp_port = free_port()
        self.runtime = RecordingRuntime(self.root, udp_port=self.udp_port, connection_timeout=2)
        self.addCleanup(self.runtime.close)
        self.server = make_server("127.0.0.1", 0, create_app(self.runtime), threaded=True, request_handler=QuietHandler)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.context = self.browser.new_context(viewport={"width": 1440, "height": 900})
        self.addCleanup(self.context.close)
        self.errors, self.failed, self.external = [], [], []
        self.context.on("page", self.observe)
        self.page = self.context.new_page()

    def observe(self, page):
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("console", lambda message: self.errors.append(message.text) if message.type == "error" else None)
        page.on("requestfailed", lambda request: self.failed.append(request.url) if request.failure != "net::ERR_ABORTED" else None)
        page.on("request", lambda request: self.external.append(request.url) if not request.url.startswith(self.base + "/") else None)

    def send(self, packets):
        wait_for(lambda: self.runtime.status()["listening"])
        self.assertTrue(bound(self.udp_port))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            for packet in packets:
                udp.sendto(packet, ("127.0.0.1", self.udp_port))

    def test_check_record_refresh_two_tabs_and_silent_stop_preserve_bytes(self):
        page = self.page
        page.goto(self.base)
        page.get_by_role("button", name="Check connection").click()
        self.send([make_packet(2), make_packet(6)])
        expect(page.get_by_role("status")).to_have_text("Last connection check passed")
        self.assertEqual(list(self.runtime.captures.iterdir()), [])
        page.get_by_role("button", name="Start recording").focus()
        page.keyboard.press("Enter")
        packets = [b"short", make_packet(2), make_packet(6), b""]
        self.send(packets)
        expect(page.get_by_role("status")).to_have_text("Recording")
        wait_for(lambda: self.runtime.status()["records_written"] == len(packets))
        other = self.context.new_page()
        other.goto(self.base)
        expect(other.get_by_role("status")).to_have_text("Recording")
        # Stopping is the only action while a recording runs, in every tab; focus follows it.
        expect(other.get_by_role("button", name="Start recording")).to_have_count(0)
        expect(other.get_by_role("button", name="Stop", exact=True)).to_be_enabled()
        job = self.runtime.status()
        page.reload()
        expect(page.get_by_role("status")).to_have_text("Recording")
        self.assertEqual(self.runtime.status()["id"], job["id"])
        expect(page.get_by_text("No recent telemetry. Recording remains open; you can stop safely.")).to_be_visible(timeout=6000)
        other.get_by_role("button", name="Stop", exact=True).click()
        expect(page.get_by_role("status")).to_have_text("Recording saved", timeout=5000)
        capture = self.runtime.captures / job["filename"]
        self.assertEqual([r.payload for r in iter_capture(capture)], packets)
        self.assertEqual(self.errors + self.failed + self.external, [])
        screenshots = os.environ.get("F1_TELEMETRY_SCREENSHOT_DIR")
        if screenshots:
            path = Path(screenshots)
            path.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(path / "task02-record-desktop.png"), full_page=True)
            page.set_viewport_size({"width": 390, "height": 844})
            page.screenshot(path=str(path / "task02-record-narrow.png"), full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)

    def test_timeout_is_actionable_and_sandbox_cannot_mutate(self):
        page = self.page
        page.goto(self.base)
        page.get_by_role("button", name="Check connection").click()
        expect(page.get_by_role("status")).to_have_text("Connection timed out", timeout=5000)
        expect(page.get_by_text("Connection timed out. Check UDP Telemetry, the Mac IP address and the game's UDP port.")).to_be_visible()
        self.assertEqual(list(self.runtime.captures.iterdir()), [])
        token = page.locator('meta[name="csrf-token"]').get_attribute("content")
        # An opaque-origin report cannot read a token or supply its own authority.
        # The request context bypasses CSP deliberately to prove server rejection too.
        rejected = self.context.request.post(self.base + "/api/app/v1/record", headers={"Origin": "null", "X-CSRF-Token": token}, data={"request_id": "a" * 32})
        self.assertEqual(rejected.status, 403)
        self.assertEqual(self.runtime.status()["state"], "timed_out")
        bundle = write_fixture(self.root, "sandbox-proof")
        (bundle / "bundle.json").unlink()
        (bundle / "report.html").write_text(
            '<!doctype html><body><script>let blocked=false;try {parent.document.querySelector("meta");} catch(e) {blocked=true;} document.body.textContent=blocked?"Parent access blocked":"Unsafe parent access";</script>',
            encoding="utf-8",
        )
        bundle_id = write_bundle_manifest(bundle)
        import_bundles(self.runtime.library_database, [bundle])
        page.goto(self.base + "/reports/" + bundle_id)
        frame = page.frame_locator('iframe[title="Driver analysis report"]')
        expect(frame.locator("body")).to_have_text("Parent access blocked")
        self.assertNotIn("allow-same-origin", page.locator("iframe").get_attribute("sandbox"))
        self.assertEqual(self.errors + self.failed + self.external, [])
