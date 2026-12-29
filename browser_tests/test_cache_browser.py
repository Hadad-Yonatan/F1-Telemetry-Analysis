"""Real Chromium checks of the Settings analysis cache panel: summary, clear, busy and refresh."""

import os
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

from f1_telemetry import app_analysis
from f1_telemetry.analysis_cache import AnalysisCache
from f1_telemetry.app_runtime import RecordingRuntime
from f1_telemetry.lap_analysis import analyze_capture
from f1_telemetry.local_app import create_app
from tests.test_app_analysis import write_time_trial
from tests.test_app_runtime import wait_for

PROOF = os.environ.get("F1_TELEMETRY_SCREENSHOT_DIR")


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


class CacheBrowserTests(unittest.TestCase):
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
        self.hold = self.root / "hold"
        holding = patch.dict(os.environ, {app_analysis.TEST_HOLD_ENV: str(self.hold)})
        holding.start()
        self.addCleanup(holding.stop)
        self.runtime = RecordingRuntime(self.root / "data", connection_timeout=5)
        self.server = make_server("127.0.0.1", 0, create_app(self.runtime), threaded=True, request_handler=QuietHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.stop_app)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.errors, self.external = [], []
        self.capture = write_time_trial(self.runtime.captures / "tt.f1cap")
        analyze_capture(self.capture, motion="auto", session_policy="time-trial",
                        cache=AnalysisCache(app_analysis.cache_root(self.runtime)))

    def stop_app(self):
        self.server.shutdown()
        self.server.server_close()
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

    def assert_clean(self, page, *, allow_failed_requests=False):
        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        self.assertLessEqual(overflow, 0)
        errors = [error for error in self.errors if not (allow_failed_requests and "Failed to load resource" in error)]
        self.assertEqual(errors, [])
        self.assertEqual(self.external, [])

    def shot(self, page, name):
        if PROOF:
            Path(PROOF).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(PROOF) / f"task12-{name}.png"), full_page=True)

    def test_clear_derived_cache_updates_summary_and_survives_refresh(self):
        for width, height, label in ((1440, 900, "desktop"), (390, 844, "narrow")):
            with self.subTest(label=label):
                if label == "narrow":
                    # Store an entry again so the narrow view also shows a populated cache.
                    analyze_capture(self.capture, motion="auto", session_policy="time-trial",
                                    cache=AnalysisCache(app_analysis.cache_root(self.runtime)))
                page = self.page(width, height)
                page.goto(self.base + "/settings")
                panel = page.locator("#cache-panel")
                if label == "desktop":
                    expect(panel).to_be_hidden()
                    page.locator("#maintenance > summary").click()
                expect(panel.get_by_role("heading", name="Analysis cache")).to_be_visible()
                expect(page.locator("#cache-summary")).to_contain_text("1 entry ·")
                expect(page.locator('#storage-table tr[data-key="cache"]')).to_contain_text("1 entry")
                expect(panel).to_contain_text("Clearing removes only derived cache files.")
                self.shot(page, f"settings-cache-{label}")
                page.get_by_role("button", name="Clear derived cache").click()
                expect(page.locator("#cache-status")).to_contain_text("Analysis cache cleared: 1 file removed")
                expect(page.locator("#cache-status")).to_contain_text(
                    "Recordings, analysis results, the session index and settings were not changed.")
                expect(page.locator("#cache-summary")).to_have_text("Empty.")
                expect(page.locator('#storage-table tr[data-key="cache"] td').first).to_have_text("Empty")
                expect(page.get_by_role("button", name="Clear derived cache")).to_be_enabled()
                self.assertEqual([path.name for path in app_analysis.cache_root(self.runtime).iterdir()], [])
                self.assertTrue(self.capture.exists())
                self.shot(page, f"settings-cache-cleared-{label}")
                page.reload()
                expect(page.locator("#cache-status")).to_contain_text("Last clear: Analysis cache cleared")
                self.assert_clean(page)

    def test_clear_is_refused_while_another_operation_runs(self):
        page = self.page()
        page.goto(self.base + "/settings")
        token = page.locator('meta[name="csrf-token"]').get_attribute("content")
        capture_id = page.evaluate("""async () => {
            const response = await fetch('/api/app/v1/captures');
            return (await response.json()).data.captures[0].id;
        }""")
        self.hold.touch()
        verify = page.evaluate("""async ([id, token, request]) => {
            const response = await fetch(`/api/app/v1/captures/${id}/verify`, {method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-CSRF-Token': token},
                body: JSON.stringify({request_id: request})});
            return (await response.json()).data.job.id;
        }""", [capture_id, token, uuid.uuid4().hex])
        wait_for(lambda: self.runtime.status(verify)["state"] in ("completed",), timeout=20)
        analysis = page.evaluate("""async ([id, token, request]) => {
            const response = await fetch(`/api/app/v1/captures/${id}/analyze`, {method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-CSRF-Token': token},
                body: JSON.stringify({request_id: request})});
            return (await response.json()).data.job.id;
        }""", [capture_id, token, uuid.uuid4().hex])
        wait_for(lambda: self.runtime.status(analysis).get("worker_pid"))
        page.locator("#maintenance > summary").click()
        page.get_by_role("button", name="Clear derived cache").click()
        expect(page.locator("#cache-error")).to_contain_text("A recording is being analysed. Wait for it to finish or cancel it in Sessions or on its lap selection page.")
        expect(page.locator("#cache-summary")).to_contain_text("1 entry")
        self.hold.unlink()
        wait_for(lambda: self.runtime.status(analysis)["state"] == "ready", timeout=30)
        self.assert_clean(page, allow_failed_requests=True)


if __name__ == "__main__":
    unittest.main()
