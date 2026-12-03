"""Real Chromium checks for Fix 14P: busy wording per kind and client-side UDP port validation."""

import os
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

from f1_telemetry.app_runtime import RecordingRuntime
from f1_telemetry.local_app import create_app
from tests.test_app_runtime import free_port, wait_for

PROOF = os.environ.get("F1_TELEMETRY_SCREENSHOT_DIR")


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


class PolishBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="f1-fix14p-browser-")
        self.addCleanup(temp.cleanup)
        self.runtime = RecordingRuntime(Path(temp.name).resolve() / "data", udp_port=free_port(), connection_timeout=2)
        self.addCleanup(self.runtime.close)
        server = make_server("127.0.0.1", 0, create_app(self.runtime), threaded=True, request_handler=QuietHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.errors, self.requests = [], []

    def page(self, width=1440, height=900):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("console", lambda message: self.errors.append(message.text) if message.type == "error" else None)
        page.on("request", lambda request: self.requests.append((request.method, request.url)))
        return page

    def shot(self, page, name):
        if not PROOF:
            return
        Path(PROOF).mkdir(parents=True, exist_ok=True)
        size = page.viewport_size
        for width, height in ((1440, 900), (390, 844)):
            page.set_viewport_size({"width": width, "height": height})
            page.screenshot(path=str(Path(PROOF) / f"fix14p-{name}-{width}.png"), full_page=True)
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
        page.set_viewport_size(size)

    def background(self, kind):
        started = threading.Event()

        def work(job, stop, update):
            started.set()
            stop.wait(20)
            return "cancelled", "Cancelled.", None

        job = self.runtime.start_background(kind, uuid.uuid4().hex, None, {"state": "working", "stage": "Working"}, work)
        started.wait(2)
        return job

    def test_busy_header_and_record_name_only_real_cancel_places(self):
        wait = "Recording and connection checks are unavailable until it finishes."
        cases = (
            ("demo", "Demo", "Building the synthetic demo", f"{wait} Cancel it in Sessions or on the Demo page.",
             ("Open Sessions", "/sessions")),
            ("demo-reset", "Demo", "Removing the synthetic demo data", f"{wait} It can’t be cancelled.",
             ("Open Sessions", "/sessions")),
            ("clear_cache", "Cache", "Clearing the analysis cache",
             f"{wait} It was started in Settings and can’t be cancelled.", ("Open Settings", "/settings")),
            ("some_future_kind", "Busy", "Working on another operation", wait, ("Open Sessions", "/sessions")),
        )
        page = self.page()
        for kind, plate, label, reason, (link_text, href) in cases:
            with self.subTest(kind=kind):
                job = self.background(kind)
                page.goto(self.base)
                expect(page.locator("#record-plate")).to_have_text(plate)
                expect(page.locator("#state")).to_have_text(label)
                expect(page.locator("#message")).to_have_text(reason)
                expect(page.get_by_role("button", name="Start recording")).to_be_disabled()
                page.goto(self.base + "/analysis")
                strip = page.get_by_role("complementary", name="Recording status")
                expect(strip).to_have_attribute("data-state", "busy")
                expect(strip.locator("#board-plate")).to_have_text(plate)
                expect(strip.locator("#board-label")).to_have_text(label)
                expect(strip.locator("#board-meta")).to_have_text(reason)
                expect(strip.get_by_role("link", name=link_text)).to_have_attribute("href", href)
                if kind == "demo":
                    self.shot(page, "header-busy-demo")
                self.runtime.stop(job["id"])
                wait_for(lambda: self.runtime.background_status() is None)
        self.assertEqual(self.errors, [])

    def test_invalid_ports_are_explained_without_a_request(self):
        for width, height in ((1440, 900), (390, 844)):
            page = self.page(width, height)
            self.requests.clear()
            page.goto(self.base + "/settings")
            field = page.get_by_label("UDP port")
            saved = field.input_value()
            for value in ("abc", "0", "65536", "-5", "1.5", "", "123456"):
                with self.subTest(width=width, value=value):
                    field.fill(value)
                    page.get_by_role("button", name="Save port").click()
                    expect(page.locator("#port-message")).to_have_text(
                        f"Enter a UDP port as a whole number from 1 to 65535. The saved port is still {saved}.")
                    expect(field).to_have_attribute("aria-invalid", "true")
                    expect(page.locator("#port-echo")).to_have_text(saved)
            if width == 390:
                self.shot(page, "settings-invalid-port")
            self.assertEqual([url for method, url in self.requests if url.endswith("/settings/udp-port")], [])
            # A valid port still goes to the server, which stays the authority.
            field.fill("20800")
            field.press("Enter")
            expect(page.locator("#port-message")).to_have_text("Saved. The next connection check or recording uses port 20800.")
            expect(field).not_to_have_attribute("aria-invalid", "true")
            self.assertEqual(self.runtime.udp_port, 20800)
            self.runtime.set_udp_port(int(saved))
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
