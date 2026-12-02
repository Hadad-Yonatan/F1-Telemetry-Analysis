"""Real Chromium journey through the synthetic demo (Task 13B).

Fresh data folder -> Sessions -> Open demo -> ready -> choose a different reference ->
workspace findings -> reset, at 1440x900 and 390x844, with no external requests and no
console errors. Set F1_TELEMETRY_DEMO_SCREENSHOTS to a directory to save screenshots.
"""

import os
import tempfile
import threading
import unittest
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

from f1_telemetry.app_runtime import RecordingRuntime
from f1_telemetry.local_app import create_app
from tests.test_app_runtime import free_port

SIZES = ((1440, 900), (390, 844))
SCREENSHOTS = os.environ.get("F1_TELEMETRY_DEMO_SCREENSHOTS")
BANNER = "Synthetic demo — not real telemetry"


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


class DemoBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="t13b-demo-browser-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.runtime = RecordingRuntime(self.root / "data", udp_port=free_port(), connection_timeout=5)
        self.app = create_app(self.runtime)
        self.server = make_server("127.0.0.1", 0, self.app, threaded=True, request_handler=QuietHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.stop_app)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.errors, self.external = [], []

    def stop_app(self):
        self.server.shutdown()
        self.server.server_close()
        self.runtime.close()

    def page(self, width, height):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("console", lambda message: self.errors.append(message.text) if message.type == "error" else None)
        page.on("request", lambda request: None if request.url.startswith(self.base) else self.external.append(request.url))
        return page

    def shot(self, page, name, width):
        if SCREENSHOTS:
            Path(SCREENSHOTS).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(SCREENSHOTS) / f"{name}-{width}.png"), full_page=True)

    def no_horizontal_overflow(self, page):
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"),
                             page.evaluate("document.documentElement.clientWidth") + 1)

    def test_fresh_setup_open_demo_choose_laps_inspect_and_reset(self):
        real = ("captures", "library", "analysis")
        before = {name: sorted(p.name for p in (self.root / "data" / name).iterdir())
                  if (self.root / "data" / name).exists() else None for name in real}
        for width, height in SIZES:
            with self.subTest(size=f"{width}x{height}"):
                page = self.page(width, height)
                page.goto(f"{self.base}/sessions")
                page.locator("#open-demo").click()
                expect(page).to_have_url(f"{self.base}/demo")
                expect(page.locator("#demo-banner")).to_contain_text(BANNER)
                expect(page.locator("#demo")).to_have_attribute("data-state", "empty")
                self.shot(page, "demo-empty", width)
                page.locator("#demo-open").click()
                expect(page.locator("#demo")).to_have_attribute("data-state", "ready", timeout=30_000)
                expect(page.locator("#demo-summary")).to_contain_text("reference lap 3 against laps 1, 2 and 5")
                expect(page.locator("#demo-lap-rows tr[data-lap='4']")).to_contain_text("invalid")
                expect(page.locator("#demo-lap-rows tr[data-lap='6'] input[type=radio]")).to_be_disabled()
                self.no_horizontal_overflow(page)

                # Choose a different reference: lap 1 against laps 3 and 5.
                page.locator("#demo-lap-rows tr[data-lap='1'] input[type=radio]").check()
                page.locator("#demo-lap-rows tr[data-lap='2'] input[type=checkbox]").uncheck()
                expect(page.locator("#demo-selection")).to_contain_text("Reference lap 1 against laps 3 and 5")
                page.locator("#demo-lap-run").click()
                expect(page.locator("#demo-summary")).to_contain_text("reference lap 1 against laps 3 and 5",
                                                                      timeout=30_000)
                expect(page.locator("#demo-message")).to_contain_text("Synthetic demo ready")
                self.shot(page, "demo-ready", width)

                page.locator("#demo-workspace").click()
                expect(page).to_have_url(f"{self.base}/demo/workspace")
                expect(page.locator("#demo-banner")).to_contain_text(BANNER)
                expect(page.locator("#workspace-title")).to_have_text("Synthetic demo session")
                expect(page.locator("#workspace-identity")).to_contain_text("Synthetic demo circuit (fictional)")
                expect(page.locator("#workspace-identity")).to_contain_text("reference lap 1 against laps 3 and 5")
                expect(page.locator("#workspace-identity")).not_to_contain_text("Track 99")
                expect(page.locator("#workspace-demo")).to_contain_text("Synthetic demo data")
                findings = page.locator("#workspace-findings .findings-lap")
                expect(findings).to_have_count(2)
                expect(page.locator("#workspace-findings .findings-region").first).to_be_visible()
                expect(page.locator("#workspace-findings [data-chart-link]").first).to_be_visible()
                frame = page.frame_locator("#workspace-frame")
                expect(frame.locator("body")).not_to_be_empty(timeout=15_000)
                page.locator("#workspace-findings [data-chart-link]").first.click()
                expect(page.locator(".workspace-controls a", has_text="Download offline report")).to_have_attribute(
                    "download", "synthetic-demo-report.html")
                self.no_horizontal_overflow(page)
                self.shot(page, "demo-workspace", width)

                page.locator(".workspace-controls a", has_text="Back to demo").click()
                expect(page.locator("#demo")).to_have_attribute("data-state", "ready")
                page.locator("#demo-reset").click()
                expect(page.locator("#demo")).to_have_attribute("data-state", "empty", timeout=30_000)
                expect(page.locator("#demo-message")).to_contain_text("Synthetic demo data removed")
                self.assertFalse((self.root / "data" / "demo").exists())
                self.assertEqual(page.request.get(f"{self.base}/demo/workspace").status, 404)

        after = {name: sorted(p.name for p in (self.root / "data" / name).iterdir())
                 if (self.root / "data" / name).exists() else None for name in real}
        self.assertEqual(before, after)
        self.assertEqual(self.errors, [])
        self.assertEqual(self.external, [])


if __name__ == "__main__":
    unittest.main()
