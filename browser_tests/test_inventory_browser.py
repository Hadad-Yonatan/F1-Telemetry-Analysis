"""Real Chromium checks of the Sessions recording inventory against the production app."""

import os
import re
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

from f1_telemetry import app_inventory
from f1_telemetry.app_runtime import RecordingRuntime
from f1_telemetry.library import import_bundles
from f1_telemetry.local_app import create_app
from tests.test_app_inventory import write_capture
from tests.test_app_runtime import free_port
from tests.test_capture_inventory import session_packet
from tests.test_library import write_fixture

SIZES = ((1440, 900), (1280, 800), (390, 844))
# The longest allowed title (120 characters), with one unbroken word for overflow checks.
LONG_NAME = ("Spa practice stint extraordinarily-long-descriptive-title-without-any-spaces-for-overflow " * 2)[:120].strip()
# Optional: save layout screenshots for manual review (never written by default).
PROOF = os.environ.get("INVENTORY_SCREENSHOT_DIR")
real_inspect = app_inventory.inspect_capture


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


class InventoryBrowserTests(unittest.TestCase):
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
        self.runtime = RecordingRuntime(self.root / "data", udp_port=free_port(), connection_timeout=5)
        self.server = make_server("127.0.0.1", 0, create_app(self.runtime), threaded=True, request_handler=QuietHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.stop_app)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.errors, self.external = [], []

    def stop_app(self):
        self.server.shutdown()
        self.server.server_close()
        self.runtime.close()

    def populate(self):
        bundle = write_fixture(self.root / "fixtures", "bundle")
        import_bundles(self.runtime.library_database, [bundle])
        captures = self.runtime.captures
        shutil.copy(self.root / "fixtures" / "sample.f1cap", captures / "analysed.f1cap")
        write_capture(captures / "trial.f1cap", [session_packet(track=10, length=7004, mode=18)] * 3)
        write_capture(captures / "two.f1cap", [session_packet(uid=1), session_packet(uid=2)])

    def page(self, width=1440, height=900):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("console", lambda message: self.errors.append(message.text) if message.type == "error" else None)
        page.on("request", lambda request: self.external.append(request.url)
                if not request.url.startswith(self.base) else None)
        return page

    def row(self, page, text):
        return page.locator("#inventory-list tbody tr", has_text=text)

    def verify_all(self, page):
        for name in ("analysed.f1cap", "trial.f1cap", "two.f1cap"):
            row = self.row(page, name)
            row.locator("summary").click()
            row.get_by_role("button", name="Verify only").click()
            expect(page.locator("#inventory-message")).not_to_be_empty(timeout=10000)
            expect(row.locator(".state-tag").first).not_to_have_text("Verifying", timeout=10000)
            page.locator("#inventory-message").evaluate("node => node.textContent = ''")

    def assert_no_overflow(self, page):
        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        self.assertLessEqual(overflow, 0)

    def screenshot(self, page, name):
        if PROOF:
            Path(PROOF).mkdir(parents=True, exist_ok=True)
            width = page.viewport_size["width"]
            page.screenshot(path=str(Path(PROOF) / f"{name}-{width}.png"), full_page=True)

    def test_empty_inventory_states_at_every_size(self):
        for width, height in SIZES:
            with self.subTest(width=width):
                page = self.page(width, height)
                page.goto(f"{self.base}/sessions")
                expect(page.locator("#inventory-list")).to_contain_text("No recordings yet.")
                expect(page.locator("#inventory-summary")).to_have_text("0 recordings.")
                expect(page.locator("#inventory-list").get_by_role("link", name="Go to Record")).to_be_visible()
                self.assert_no_overflow(page)
                self.screenshot(page, "empty")
        self.assertEqual(self.errors, [])
        self.assertEqual(self.external, [])

    def test_newest_is_first_and_polling_keeps_a_half_typed_name(self):
        self.populate()
        page = self.page()
        page.goto(f"{self.base}/sessions")
        self.verify_all(page)
        dates = page.locator('#inventory-list [data-label="Recorded"]').all_inner_texts()
        self.assertEqual(dates, sorted(dates, reverse=True), dates)
        row = self.row(page, "trial.f1cap")
        row.locator("summary").click()
        row.get_by_role("button", name="Rename trial.f1cap").click()
        field = page.locator("#inventory-list input")
        field.fill("Half typed")
        with page.expect_response("**/api/app/v1/status*", timeout=10000):
            pass
        page.wait_for_timeout(300)
        expect(field).to_have_value("Half typed")
        expect(field).to_be_focused()
        self.assertEqual(self.errors, [])

    def test_unavailable_inventory_shows_error_and_retry(self):
        page = self.page()
        page.route("**/api/app/v1/captures", lambda route: route.fulfill(
            status=503, content_type="application/json",
            body='{"schema_version": 1, "error": {"status": 503, "message": "Local operation storage is unavailable."}}'))
        page.goto(f"{self.base}/sessions")
        expect(page.locator("#inventory-list")).to_contain_text("Couldn’t load recordings.")
        expect(page.locator("#inventory-list")).to_contain_text("Local operation storage is unavailable.")
        page.unroute("**/api/app/v1/captures")
        page.get_by_role("button", name="Try again").click()
        expect(page.locator("#inventory-summary")).to_have_text("0 recordings.")

    def test_browse_verify_filter_rename_archive_and_open_result(self):
        self.populate()
        page = self.page()
        page.goto(f"{self.base}/sessions")
        expect(page.locator("#inventory-summary")).to_have_text("3 recordings.")
        for name in ("analysed.f1cap", "trial.f1cap", "two.f1cap"):
            expect(self.row(page, name).locator(".state-tag").first).to_have_text("Unverified")
            expect(self.row(page, name)).to_contain_text("Unknown")
        self.verify_all(page)
        expect(self.row(page, "trial.f1cap")).to_contain_text("Verified")
        expect(self.row(page, "trial.f1cap")).to_contain_text("Time Trial")
        expect(self.row(page, "trial.f1cap")).to_contain_text("Unanalysed")
        expect(self.row(page, "two.f1cap")).to_contain_text("More than one session recorded")
        expect(self.row(page, "two.f1cap").locator(".state-tag").first).to_have_text("Invalid")

        # Filters: state, search, track and their empty state.
        page.locator("#inventory-filter-details > summary").click()
        page.get_by_label("State", exact=True).select_option("invalid")
        expect(page.locator("#inventory-list tbody tr")).to_have_count(1)
        expect(page.locator("#inventory-summary")).to_have_text("1 recording of 3 matches these filters.")
        page.get_by_label("State", exact=True).select_option("ready")
        expect(page.locator("#inventory-list tbody tr")).to_have_count(1)
        expect(self.row(page, "analysed.f1cap")).to_be_visible()
        page.get_by_label("State", exact=True).select_option("")
        page.get_by_label("Search recordings", exact=True).fill("no such recording")
        expect(page.locator("#inventory-list")).to_contain_text("No recordings match these filters.")
        page.locator("#inventory-list").get_by_role("button", name="Clear filters").click()
        expect(page.locator("#inventory-list tbody tr")).to_have_count(3)
        track = self.row(page, "trial.f1cap").locator("[data-track]").inner_text()
        page.get_by_label("Track", exact=True).select_option(track)
        expect(page.locator("#inventory-list tbody tr")).to_have_count(1)
        page.get_by_label("Track", exact=True).select_option("unknown")
        expect(page.locator("#inventory-list tbody tr")).to_have_count(2)
        page.get_by_label("Track", exact=True).select_option("")
        self.screenshot(page, "data")

        # Rename by keyboard; the raw file name stays visible and unchanged.
        self.row(page, "trial.f1cap").locator("summary").click()
        page.get_by_role("button", name="Rename trial.f1cap").focus()
        page.keyboard.press("Enter")
        field = page.get_by_label("Display name for trial.f1cap")
        expect(field).to_be_focused()
        field.fill(LONG_NAME)
        page.keyboard.press("Enter")
        expect(page.locator("#inventory-message")).to_contain_text("Renamed to")
        renamed = self.row(page, "trial.f1cap")
        expect(renamed.locator(".name-cell__title")).to_have_text(LONG_NAME.strip())
        expect(renamed.locator(".name-cell__file")).to_have_text("trial.f1cap")
        self.assertTrue((self.runtime.captures / "trial.f1cap").exists())
        page.get_by_label("Search recordings", exact=True).fill("extraordinarily")
        expect(page.locator("#inventory-list tbody tr")).to_have_count(1)
        page.get_by_label("Search recordings", exact=True).fill("")
        for width, height in SIZES:
            page.set_viewport_size({"width": width, "height": height})
            self.assert_no_overflow(page)
            name_box = renamed.locator(".name-cell__title").bounding_box()
            cell_box = renamed.locator(".name-cell").bounding_box()
            self.assertLessEqual(name_box["width"], cell_box["width"] + 1)
            self.screenshot(page, "renamed")
        page.set_viewport_size({"width": 1440, "height": 900})

        # Archive hides the row from the default view; unarchive restores it.
        self.row(page, "two.f1cap").locator("summary").click()
        self.row(page, "two.f1cap").get_by_role("button", name="Archive").click()
        expect(page.locator("#inventory-list tbody tr")).to_have_count(2)
        expect(page.locator("#inventory-summary")).to_have_text("2 recordings · 1 archived.")
        page.get_by_label("Show", exact=True).select_option("archived")
        expect(page.locator("#inventory-list tbody tr")).to_have_count(1)
        self.screenshot(page, "filtered")
        self.row(page, "two.f1cap").locator("summary").click()
        self.row(page, "two.f1cap").get_by_role("button", name="Unarchive").click()
        expect(page.locator("#inventory-list")).to_contain_text("No recordings match these filters.")
        page.get_by_label("Show", exact=True).select_option("active")
        expect(page.locator("#inventory-list tbody tr")).to_have_count(3)

        # Persisted organization survives a reload; the result link opens the telemetry workspace.
        page.reload()
        expect(self.row(page, "trial.f1cap").locator(".name-cell__title")).to_have_text(LONG_NAME.strip())
        self.row(page, "analysed.f1cap").get_by_role("link", name="Open analysis").click()
        expect(page).to_have_url(re.compile(re.escape(self.base) + r"/workspace/[0-9a-f]{64}$"))
        expect(page.get_by_role("heading", level=1)).to_be_visible()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.external, [])

    def test_verification_job_polls_survives_refresh_and_cancels(self):
        self.populate()
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow(*args, **kwargs):
            entered.set()
            release.wait(10)
            return real_inspect(*args, **kwargs)

        page = self.page()
        page.goto(f"{self.base}/sessions")
        with patch.object(app_inventory, "inspect_capture", side_effect=slow):
            self.row(page, "trial.f1cap").locator("summary").click()
            self.row(page, "trial.f1cap").get_by_role("button", name="Verify only").click()
            panel = page.locator("#inventory-job")
            expect(panel).to_be_visible()
            expect(page.locator("#inventory-job-title")).to_have_text("Verifying trial.f1cap")
            expect(page.locator("#inventory-job-meta")).to_contain_text("Checking records and checksums")
            expect(page.locator("#inventory-job-meta")).to_contain_text("0:01", timeout=5000)
            self.assertNotIn("%", page.locator("#inventory-job-meta").inner_text())
            expect(self.row(page, "trial.f1cap").locator(".state-tag").first).to_have_text("Verifying")
            expect(self.row(page, "two.f1cap").get_by_role("button", name="Verify")).to_be_disabled()
            for width, height in SIZES:
                page.set_viewport_size({"width": width, "height": height})
                self.assert_no_overflow(page)
                self.screenshot(page, "verifying")
            page.set_viewport_size({"width": 1440, "height": 900})
            # A refresh or second tab reattaches to the same running operation.
            page.reload()
            expect(page.locator("#inventory-job-title")).to_have_text("Verifying trial.f1cap")
            other = self.page()
            other.goto(f"{self.base}/sessions")
            expect(other.locator("#inventory-job")).to_be_visible()
            other.close()
            page.get_by_role("button", name="Cancel verification").click()
            expect(page.locator("#inventory-job-title")).to_have_text("Cancelling trial.f1cap")
            release.set()
            expect(page.locator("#inventory-job")).to_be_hidden(timeout=10000)
            expect(page.locator("#inventory-message")).to_contain_text("Cancelled. Nothing from this run was saved.")
            expect(self.row(page, "trial.f1cap").locator(".state-tag").first).to_have_text("Unverified")
        self.row(page, "trial.f1cap").locator("summary").click()
        self.row(page, "trial.f1cap").get_by_role("button", name="Verify only").click()
        expect(self.row(page, "trial.f1cap").locator(".state-tag").first).to_have_text("Verified", timeout=10000)
        expect(page.locator("#inventory-message")).to_contain_text("Verified: every record and checksum is intact.")
        # The recording strip stays a recording strip.
        expect(page.locator("#board-label")).to_have_text("No recording in progress")
        self.assertEqual(self.errors, [])
        self.assertEqual(self.external, [])


if __name__ == "__main__":
    unittest.main()
