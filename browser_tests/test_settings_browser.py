"""Real Chromium checks of the Settings page: UDP port, Xbox help and verified index rebuild."""

import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

from f1_telemetry import app_settings, library
from f1_telemetry.app_analysis import bundle_root
from f1_telemetry.app_runtime import RecordingRuntime
from f1_telemetry.capture_format import CaptureWriter
from f1_telemetry.local_app import create_app
from tests.test_app_runtime import free_port
from tests.test_library import write_fixture

PROOF = os.environ.get("F1_TELEMETRY_SCREENSHOT_DIR")


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


class SettingsBrowserTests(unittest.TestCase):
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
        self.server = None
        self.start_app()
        self.addCleanup(self.stop_app)
        self.errors, self.external = [], []

    def start_app(self):
        self.runtime = RecordingRuntime(self.root / "data", connection_timeout=5)
        self.server = make_server("127.0.0.1", 0, create_app(self.runtime), threaded=True, request_handler=QuietHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def stop_app(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        self.runtime.close()

    def page(self, width=1440, height=900):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("console", lambda message: self.errors.append(message.text) if message.type == "error" else None)
        page.on("request", lambda request: self.external.append(request.url)
                if not request.url.startswith("http://127.0.0.1:") else None)
        return page

    def assert_clean(self, page):
        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        self.assertLessEqual(overflow, 0)
        self.assertEqual([error for error in self.errors if "Failed to load resource" not in error], [])
        self.assertEqual(self.external, [])

    def shot(self, page, name):
        if PROOF:
            Path(PROOF).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(PROOF) / f"task09-{name}.png"), full_page=True)

    def result(self, name, created):
        source = self.root / "fixtures" / name
        source.mkdir(parents=True)
        with CaptureWriter(source / "sample.f1cap", created_unix_ns=created):
            pass
        target = bundle_root(self.runtime) / name
        target.parent.mkdir(exist_ok=True)
        shutil.copytree(write_fixture(source, name), target)

    def test_port_change_rejects_invalid_values_and_survives_restart(self):
        page = self.page()
        page.goto(self.base + "/settings")
        field = page.get_by_label("UDP port")
        expect(field).to_have_value("20777")
        expect(page.locator("#port-echo")).to_have_text("20777")
        for value in ("abc", "0", "65536", "-5"):
            with self.subTest(value=value):
                field.fill(value)
                page.get_by_role("button", name="Save port").click()
                expect(page.locator("#port-message")).to_contain_text("1 to 65535")
                expect(page.locator("#port-message")).to_contain_text("The saved port is still 20777.")
                expect(field).to_have_attribute("aria-invalid", "true")
                expect(page.locator("#port-echo")).to_have_text("20777")
        field.fill("20800")
        field.press("Enter")
        expect(page.locator("#port-message")).to_have_text("Saved. The next connection check or recording uses port 20800.")
        expect(page.locator("#port-echo")).to_have_text("20800")
        expect(page.get_by_role("button", name="Use default 20777")).to_be_visible()
        self.assertEqual(self.runtime.udp_port, 20800)
        self.stop_app()
        self.start_app()
        page.goto(self.base + "/settings")
        expect(page.get_by_label("UDP port")).to_have_value("20800")
        expect(page.locator("#status-board")).to_have_attribute("data-udp-port", "20800")
        page.get_by_role("button", name="Use default 20777").click()
        expect(page.locator("#port-echo")).to_have_text("20777")
        expect(page.get_by_role("button", name="Use default 20777")).to_be_hidden()
        self.assert_clean(page)

    def test_xbox_help_shows_lan_address_or_how_to_find_it(self):
        for address, width, height in (("192.168.1.20", 1440, 900), (None, 390, 844)):
            with self.subTest(address=address), patch.object(app_settings, "lan_address", return_value=address):
                page = self.page(width, height)
                page.goto(self.base + "/settings")
                checklist = page.locator("#xbox-checklist")
                for text in ("UDP Telemetry", "On", "UDP Broadcast Mode", "Off", "UDP IP Address", "UDP Port",
                             "20777", "UDP Format", "2025", "UDP Send Rate"):
                    expect(checklist).to_contain_text(text)
                if address:
                    expect(page.locator("#lan-address")).to_have_text(address)
                else:
                    expect(page.locator("#lan-address")).to_have_text("Unknown")
                    expect(checklist).to_contain_text("System Settings")
                expect(page.locator("#storage-table")).to_contain_text("Recordings")
                self.shot(page, f"settings-{width}")
                self.assert_clean(page)

    def test_rebuild_polls_survives_refresh_and_reports_summary(self):
        self.result("one", 1001)
        self.result("two", 1002)
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        original = library._import_bundles
        calls = []

        def paused(database, roots):
            calls.append(roots)
            if len(calls) == 1:
                entered.set()
                release.wait(15)
            return original(database, roots)

        with patch.object(library, "_import_bundles", paused):
            page = self.page(390, 844)
            page.goto(self.base + "/settings")
            page.locator("#maintenance > summary").click()
            page.get_by_role("button", name="Rebuild index").click()
            self.assertTrue(entered.wait(5))
            status = page.locator("#rebuild-status")
            expect(status).to_contain_text("Verifying and indexing results")
            expect(status).to_contain_text("0 of 2 results checked")
            expect(page.get_by_role("button", name="Rebuild index")).to_be_disabled()
            expect(page.get_by_role("button", name="Cancel rebuild")).to_be_visible()
            # Truthful elapsed time advances while the stage stays the same.
            expect(status).to_contain_text("0:01", timeout=5000)
            self.shot(page, "rebuild-running-390")
            page.reload()
            expect(page.locator("#rebuild-status")).to_contain_text("Verifying and indexing results")
            expect(page.get_by_role("button", name="Cancel rebuild")).to_be_visible()
            release.set()
            expect(page.locator("#rebuild-status")).to_have_text(
                "Session index rebuilt: 2 saved results verified, 2 indexed.", timeout=15000)
            expect(page.get_by_role("button", name="Rebuild index")).to_be_enabled()
            expect(page.get_by_role("button", name="Cancel rebuild")).to_be_hidden()
        self.assertEqual(library.verify_library(self.runtime.library_database), 2)
        page.set_viewport_size({"width": 1440, "height": 900})
        self.shot(page, "rebuild-done-1440")
        self.assert_clean(page)

    def test_rebuild_cancel_and_busy_messages(self):
        self.result("one", 1001)
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        original = library._import_bundles

        def paused(database, roots):
            entered.set()
            release.wait(15)
            return original(database, roots)

        page = self.page()
        with patch.object(library, "_import_bundles", paused):
            page.goto(self.base + "/settings")
            page.locator("#maintenance > summary").click()
            page.get_by_role("button", name="Rebuild index").click()
            self.assertTrue(entered.wait(5))
            # A second tab cannot start another expensive operation.
            other = self.page()
            other.goto(self.base + "/settings")
            expect(other.get_by_role("button", name="Rebuild index")).to_be_disabled()
            page.get_by_role("button", name="Cancel rebuild").click()
            expect(page.get_by_role("button", name="Cancelling…")).to_be_disabled()
            release.set()
            expect(page.locator("#rebuild-status")).to_contain_text("Cancelled", timeout=15000)
        self.assertEqual(library.verify_library(self.runtime.library_database), 0)
        # Busy: a background job of another kind returns the server's 409 message.
        hold = threading.Event()
        self.addCleanup(hold.set)
        self.runtime.start_background("verify", "f" * 32, None, {"state": "verifying"},
                                      lambda job, stop, update: (hold.wait(10), ("completed", "done", None))[1])
        page.get_by_role("button", name="Rebuild index").click()
        expect(page.locator("#rebuild-error")).to_contain_text("A recording is being verified. Wait for it to finish or cancel it in Sessions.")
        hold.set()
        self.assert_clean(page)


if __name__ == "__main__":
    unittest.main()
