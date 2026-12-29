"""Real Chromium: several results of one recording are told apart on Sessions."""

import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser_tests.test_inventory_browser import QuietHandler
from f1_telemetry.app_runtime import RecordingRuntime
from f1_telemetry.library import import_bundles
from f1_telemetry.local_app import create_app
from tests.test_app_runtime import free_port
from tests.test_library import write_fixture

LABELS = ("Reference lap 1 · laps 3, 5", "Reference lap 3 · laps 1, 5")
# Optional: save layout screenshots for manual review (never written by default).
PROOF = os.environ.get("SESSION_RESULTS_SCREENSHOT_DIR")


class SessionResultsBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.runtime = RecordingRuntime(self.root / "data", udp_port=free_port(), connection_timeout=5)
        server = make_server("127.0.0.1", 0, create_app(self.runtime), threaded=True, request_handler=QuietHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(self.runtime.close)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        fixtures = self.root / "fixtures"
        import_bundles(self.runtime.library_database,
                       [write_fixture(fixtures, "first", reference=1), write_fixture(fixtures, "third", reference=3)])
        shutil.copy(fixtures / "sample.f1cap", self.runtime.captures / "silverstone.f1cap")

    def test_results_have_visible_distinct_labels_at_desktop_and_phone_widths(self):
        for width, height in ((1440, 900), (390, 844)):
            with self.subTest(width=width):
                context = self.browser.new_context(viewport={"width": width, "height": height})
                self.addCleanup(context.close)
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(self.base + "/sessions")
                row = page.locator("#inventory-list tbody tr", has_text="silverstone.f1cap")
                if width == 1440:
                    row.locator("summary").click()
                    row.get_by_role("button", name="Verify only").click()
                links = row.locator(".result-links a")
                expect(links).to_have_count(2, timeout=15000)
                # Visible link text names each result's laps; the hover title only adds the algorithm.
                expect(links).to_have_text(sorted(LABELS))
                for label in LABELS:
                    link = row.get_by_role("link", name=label)
                    expect(link).to_be_visible()
                    expect(link).to_have_attribute("title", "Algorithm 1.1.0")
                expect(page.locator("#analysed-count")).to_have_text("2 analysis results from 1 recording in the library.")
                notes = page.locator("#analysed-results tbody th .state-cell__note")
                expect(notes).to_have_text(sorted(LABELS))
                for index in range(2):
                    track = page.locator("#analysed-results tbody th a").nth(index)
                    note = notes.nth(index)
                    expect(note).to_be_visible()
                    expect(track).to_have_accessible_description(note.inner_text())
                row.get_by_role("link", name=LABELS[0]).focus()
                expect(row.get_by_role("link", name=LABELS[0])).to_be_focused()
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                if PROOF:
                    row.scroll_into_view_if_needed()
                    page.screenshot(path=str(Path(PROOF) / f"sessions-two-results-{width}.png"), full_page=True)
                self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
