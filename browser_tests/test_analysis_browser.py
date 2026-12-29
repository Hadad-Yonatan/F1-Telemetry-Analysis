"""Real Chromium checks of analysing a verified recording from the Sessions page."""

import os
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

from f1_telemetry import app_analysis
from f1_telemetry.app_runtime import RecordingRuntime
from f1_telemetry.local_app import create_app
from tests.test_app_analysis import write_time_trial
from tests.test_app_runtime import free_port

# Optional: save layout screenshots for manual review (never written by default).
PROOF = os.environ.get("ANALYSIS_SCREENSHOT_DIR")


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


class AnalysisBrowserTests(unittest.TestCase):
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
        self.runtime = RecordingRuntime(self.root / "data", udp_port=free_port(), connection_timeout=5)
        self.server = make_server("127.0.0.1", 0, create_app(self.runtime), threaded=True, request_handler=QuietHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.stop_app)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.errors, self.external = [], []
        write_time_trial(self.runtime.captures / "monza-hotlap.f1cap")
        write_time_trial(self.runtime.captures / "single-lap.f1cap", laps=1, created=43)

    def stop_app(self):
        self.hold.unlink(missing_ok=True)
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
                if not request.url.startswith(self.base) else None)
        page.goto(f"{self.base}/sessions")
        return page

    def row(self, page, text):
        return page.locator("#inventory-list tbody tr", has_text=text.removesuffix(".f1cap"))

    def verify(self, page, name):
        row = self.row(page, name)
        row.locator("summary").click()
        row.get_by_role("button", name="Verify only").click()
        expect(row).to_have_attribute("data-integrity", "verified", timeout=10000)
        page.locator("#inventory-message").evaluate("node => node.textContent = ''")

    def screenshot(self, page, name):
        if PROOF:
            Path(PROOF).mkdir(parents=True, exist_ok=True)
            width = page.viewport_size["width"]
            # Narrow layouts scroll the table: bring the Analysis column into view.
            page.evaluate("""() => {
                const wrap = document.querySelector('#inventory-list .table-wrap');
                const column = [...document.querySelectorAll('#inventory-list th')].find((th) => th.textContent === 'Analysis');
                if (wrap && column) wrap.scrollLeft = column.offsetLeft - 8;
            }""")
            page.screenshot(path=str(Path(PROOF) / f"{name}-{width}.png"), full_page=True)

    def assert_clean(self, page):
        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        self.assertLessEqual(overflow, 0)
        self.assertEqual(self.errors, [])
        self.assertEqual(self.external, [])

    def analyse_to_ready(self, page, name):
        row = self.row(page, name)
        name = name.removesuffix(".f1cap")
        self.hold.touch()
        row.get_by_role("button", name=f"Analyse {name}").click()
        panel = page.locator("#inventory-job")
        expect(panel).to_be_visible()
        expect(page.locator("#inventory-job-title")).to_have_text(f"Analysing {name}")
        # Truthful stage and elapsed time, never a percentage.
        expect(page.locator("#inventory-job-meta")).to_have_text(re.compile(r"^Analysing laps · \d+:\d\d$"))
        expect(row).to_contain_text("Analysing")
        expect(page.get_by_role("button", name="Cancel analysis")).to_be_enabled()
        expect(row.get_by_role("button", name=f"Verify again {name}")).to_have_count(0)
        # Leaving and returning never cancels; the running job is shown again.
        page.reload()
        expect(page.locator("#inventory-job-title")).to_have_text(f"Analysing {name}")
        self.screenshot(page, "analysing")
        self.hold.unlink()
        expect(page.locator("#inventory-message")).to_contain_text("Analysis ready.", timeout=15000)
        expect(panel).to_be_hidden()
        expect(row.get_by_role("link", name=f"Open {name}")).to_be_visible()
        expect(row.get_by_role("button", name=f"Analyse {name}")).to_have_count(0)
        # The analysed-sessions list refreshes in place: the new result is listed, nothing reads as stale.
        bundle_id = page.locator("#inventory-message").get_by_role("link", name="Open analysis").get_attribute("href").rsplit("/", 1)[1]
        expect(page.locator(f'#analysed-results a[href="/sessions/{bundle_id}"]')).to_have_count(1)
        expect(page.locator("#analysed-stale")).to_have_count(0)
        self.screenshot(page, "ready")
        self.assert_clean(page)
        page.locator("#inventory-message").get_by_role("link", name="Open analysis").click()
        expect(page).to_have_url(re.compile(r"/workspace/[0-9a-f]{64}$"))
        expect(page.locator("h1")).to_be_visible()
        self.assert_clean(page)

    def test_analyse_shows_stage_then_ready_and_opens_the_result(self):
        write_time_trial(self.runtime.captures / "suzuka-hotlap.f1cap", created=45)
        page = self.page()
        self.verify(page, "monza-hotlap.f1cap")
        self.verify(page, "suzuka-hotlap.f1cap")
        self.analyse_to_ready(page, "monza-hotlap.f1cap")
        self.analyse_to_ready(self.page(390, 844), "suzuka-hotlap.f1cap")

    def test_one_press_verifies_then_analyses_a_new_recording(self):
        page = self.page(390, 844)
        row = self.row(page, "monza-hotlap.f1cap")
        # One filled action per row; the rest waits under More.
        expect(row.locator(".btn--primary")).to_have_count(1)
        row.get_by_role("button", name="Verify and analyse monza-hotlap").click()
        expect(page.locator("#inventory-message").get_by_role("link", name="Open analysis")).to_be_visible(timeout=30000)
        # Done: one plain Open, and no status to read.
        expect(row.locator(".btn--primary, .state-tag")).to_have_count(0)
        expect(row.get_by_role("link", name="Open monza-hotlap")).to_be_visible()
        self.assert_clean(page)

    def test_a_recording_that_fails_verification_is_not_analysed(self):
        path = self.runtime.captures / "monza-hotlap.f1cap"
        content = bytearray(path.read_bytes())
        content[len(content) // 2] ^= 0xFF
        path.write_bytes(content)
        page = self.page()
        row = self.row(page, "monza-hotlap.f1cap")
        row.get_by_role("button", name="Verify and analyse monza-hotlap").click()
        expect(row).to_have_attribute("data-integrity", "invalid", timeout=10000)
        expect(row.locator(".state-tag")).not_to_be_empty()
        expect(page.locator("#inventory-job")).to_be_hidden()
        self.assertFalse((self.runtime.root / "analysis").exists() and any((self.runtime.root / "analysis").iterdir()))
        self.assert_clean(page)

    def test_a_half_typed_name_survives_polling_and_the_end_of_a_job(self):
        page = self.page()
        self.verify(page, "monza-hotlap.f1cap")
        self.hold.touch()
        self.row(page, "monza-hotlap.f1cap").get_by_role("button", name="Analyse monza-hotlap").click()
        other = self.row(page, "single-lap.f1cap")
        other.locator("summary").click()
        other.get_by_role("button", name="Rename single-lap").click()
        field = page.locator("#inventory-list input")
        expect(field).to_be_focused()
        page.keyboard.type("Half typed")
        page.keyboard.press("ArrowLeft")
        for _ in range(2):
            with page.expect_response("**/api/app/v1/jobs/*", timeout=10000):
                pass
        expect(field).to_have_value("Half typed")
        self.hold.unlink()
        expect(page.locator("#inventory-message")).to_contain_text("Analysis ready", timeout=30000)
        expect(self.row(page, "monza-hotlap.f1cap").get_by_role("link", name="Open monza-hotlap")).to_be_visible()
        expect(field).to_have_value("Half typed")
        expect(field).to_be_focused()
        self.assertEqual(field.evaluate("node => node.selectionStart"), len("Half type"))
        self.assert_clean(page)

    def test_a_slow_start_does_not_pull_focus_from_where_the_reader_went(self):
        page = self.page()
        expect(self.row(page, "monza-hotlap.f1cap")).to_be_visible()
        page.evaluate("""() => { const real = window.fetch; window.fetch = async (url, options) => {
            if (String(url).endsWith("/verify")) await new Promise((done) => setTimeout(done, 1000));
            return real(url, options); }; }""")
        row = self.row(page, "monza-hotlap.f1cap")
        row.get_by_role("button", name="Verify and analyse monza-hotlap").click()
        search = page.get_by_label("Search recordings", exact=True)
        search.click()
        expect(page.get_by_role("button", name="Cancel verification")).to_be_visible(timeout=10000)
        expect(search).to_be_focused()
        self.assert_clean(page)

    def test_the_automatic_second_step_never_takes_focus(self):
        self.hold.touch()
        page = self.page()
        self.row(page, "monza-hotlap.f1cap").get_by_role("button", name="Verify and analyse monza-hotlap").click()
        expect(page.get_by_role("button", name="Cancel verification")).to_be_focused()
        expect(page.locator("#inventory-job-meta")).to_contain_text("analysis starts next, keep this page open")
        search = page.get_by_label("Search recordings", exact=True)
        search.click()
        page.keyboard.type("mon")
        expect(page.get_by_role("button", name="Cancel analysis")).to_be_visible(timeout=10000)
        expect(search).to_be_focused()
        page.keyboard.press("Space")
        expect(search).to_have_value("mon ")
        self.hold.unlink()
        expect(page.locator("#inventory-message")).to_contain_text("Analysis ready", timeout=30000)
        self.assert_clean(page)

    def test_cancel_between_the_two_steps_stops_the_analysis(self):
        page = self.page()
        expect(self.row(page, "monza-hotlap.f1cap")).to_be_visible()
        # Slow only the listing that follows verification, to hold the gap between the steps open.
        page.evaluate("""() => { const real = window.fetch; window.fetch = async (url, options) => {
            if (String(url).endsWith("/captures")) { document.body.dataset.gap = "1"; await new Promise((done) => setTimeout(done, 1500)); }
            return real(url, options); }; }""")
        row = self.row(page, "monza-hotlap.f1cap")
        row.get_by_role("button", name="Verify and analyse monza-hotlap").click()
        expect(page.locator("body")).to_have_attribute("data-gap", "1", timeout=10000)
        page.locator("#inventory-cancel").click()
        expect(page.locator("#inventory-message")).to_have_text("Cancelled before analysis started. The recording stays verified.")
        expect(row).to_have_attribute("data-integrity", "verified", timeout=10000)
        expect(row.get_by_role("button", name="Analyse monza-hotlap", exact=True)).to_be_enabled()
        self.assertFalse((self.runtime.root / "analysis").exists() and any((self.runtime.root / "analysis").iterdir()))
        self.assert_clean(page)

    def test_cancel_returns_the_recording_to_unanalysed(self):
        page = self.page()
        self.verify(page, "monza-hotlap.f1cap")
        self.hold.touch()
        row = self.row(page, "monza-hotlap.f1cap")
        row.get_by_role("button", name="Analyse monza-hotlap").click()
        expect(page.locator("#inventory-job-title")).to_have_text("Analysing monza-hotlap")
        page.get_by_role("button", name="Cancel analysis").click()
        expect(page.locator("#inventory-message")).to_have_text("Cancelled. Nothing from this run was saved.", timeout=10000)
        expect(page.locator("#inventory-job")).to_be_hidden()
        expect(row.get_by_role("button", name="Analyse monza-hotlap")).to_be_enabled()
        self.assertFalse((self.runtime.root / "analysis").exists() and any((self.runtime.root / "analysis").iterdir()))
        self.assert_clean(page)

    def test_no_comparable_laps_failed_and_not_analysable_states(self):
        for width, height in ((1440, 900), (390, 844)):
            with self.subTest(width=width):
                page = self.page(width, height)
                if width == 1440:
                    self.verify(page, "single-lap.f1cap")
                    row = self.row(page, "single-lap.f1cap")
                    row.get_by_role("button", name="Analyse single-lap").click()
                    expect(page.locator("#inventory-message")).to_contain_text("No comparable laps", timeout=15000)
                    self.verify(page, "monza-hotlap.f1cap")
                    with patch.object(app_analysis, "_verified", side_effect=ValueError("broken")):
                        self.row(page, "monza-hotlap.f1cap").get_by_role("button", name="Analyse monza-hotlap").click()
                        expect(page.locator("#inventory-message")).to_contain_text(
                            "The analysis produced an incomplete result.", timeout=15000)
                    page.reload()
                row = self.row(page, "single-lap.f1cap")
                expect(row).to_contain_text("Needs two valid laps")
                expect(row.get_by_role("button", name="Analyse single-lap")).to_have_count(0)
                failed = self.row(page, "monza-hotlap.f1cap")
                expect(failed).to_contain_text("Analysis failed")
                expect(failed.get_by_role("button", name="Analyse again monza-hotlap")).to_be_visible()
                self.screenshot(page, "no-laps-failed")
                self.assert_clean(page)


    def test_unsupported_and_unverified_reasons(self):
        write_time_trial(self.runtime.captures / "practice.f1cap", session_type=1, created=44)
        page = self.page()
        self.verify(page, "practice.f1cap")
        practice = self.row(page, "practice.f1cap")
        expect(practice).to_contain_text("Only Time Trial can be analysed")
        expect(practice.get_by_role("button", name="Analyse practice")).to_have_count(0)
        unverified = self.row(page, "monza-hotlap.f1cap")
        expect(unverified.get_by_role("button", name="Verify and analyse monza-hotlap")).to_be_visible()
        expect(unverified.get_by_role("button", name="Analyse monza-hotlap", exact=True)).to_have_count(0)
        self.assert_clean(page)


if __name__ == "__main__":
    unittest.main()
