"""Real Chromium checks of choosing the reference and comparison laps after the first analysis."""

import os
import re
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

from f1_telemetry import app_analysis
from f1_telemetry.analysis_output import write_analysis_bundle
from f1_telemetry.app_runtime import TERMINAL, RecordingRuntime
from f1_telemetry.lap_analysis import analyze_capture
from f1_telemetry.local_app import create_app
from tests.test_app_analysis import files
from tests.test_app_inventory import rows
from tests.test_app_lap_selection import write_laps
from tests.test_app_runtime import free_port, wait_for

# Optional: save layout screenshots for manual review (never written by default).
PROOF = os.environ.get("LAPS_SCREENSHOT_DIR")


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


class LapSelectionBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="t6-laps-browser-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.hold = self.root / "hold"
        holding = patch.dict(os.environ, {app_analysis.TEST_HOLD_ENV: str(self.hold)})
        holding.start()
        self.addCleanup(holding.stop)
        self.runtime = RecordingRuntime(self.root / "data", udp_port=free_port(), connection_timeout=5)
        app = create_app(self.runtime)
        self.server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.stop_app)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.errors, self.external, self.posts = [], [], []
        self.capture = write_laps(self.runtime.captures / "monza-hotlap.f1cap")
        self.capture_id, self.first = self.first_analysis(app)

    def first_analysis(self, app):
        """Verify and analyse once through the API, as Sessions would."""
        client = app.test_client()
        token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/sessions").text)[1]
        headers = {"Origin": "http://localhost", "X-CSRF-Token": token}

        def finished(job_id):
            return wait_for(lambda: (job := client.get(f"/api/app/v1/jobs/{job_id}").json["data"]["job"])
                            and job["state"] in TERMINAL and job, timeout=20)

        capture_id = client.get("/api/app/v1/captures").json["data"]["captures"][0]["id"]
        for action in ("verify", "analyze"):
            job = client.post(f"/api/app/v1/captures/{capture_id}/{action}", headers=headers,
                              json={"request_id": uuid.uuid4().hex}).json["data"]["job"]
            final = finished(job["id"])
        self.assertEqual(final["state"], "ready", final)
        return capture_id, final

    def stop_app(self):
        self.hold.unlink(missing_ok=True)
        self.server.shutdown()
        self.server.server_close()
        self.runtime.close()

    def page(self, path, width=1440, height=900):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("console", lambda message: self.errors.append(message.text) if message.type == "error" else None)
        page.on("request", self.track)
        page.goto(self.base + path)
        return page

    def track(self, request):
        if not request.url.startswith(self.base):
            self.external.append(request.url)
        elif request.method == "POST" and request.url.endswith("/analyze"):
            self.posts.append(request.post_data)

    def chooser(self, query=""):
        page = self.page(f"/analysis/{self.capture_id}{query}")
        expect(page.locator("#lap-choice")).to_have_attribute("data-state", "ready")
        return page

    def lap(self, page, number):
        return page.locator(f'#lap-rows tr[data-lap="{number}"]')

    def reference(self, page):
        return page.evaluate("document.querySelector('#lap-rows input[name=reference]:checked')?.value")

    def compared(self, page):
        return page.evaluate("[...document.querySelectorAll('#lap-rows input[name=compare]:checked')].map(i => +i.value)")

    def analyze_jobs(self):
        return rows(self.runtime.database, "SELECT COUNT(*) FROM jobs WHERE kind='analyze'")[0][0]

    def assert_clean(self):
        self.assertEqual(self.errors, [])
        self.assertEqual(self.external, [])

    def screenshot(self, page, name):
        if PROOF:
            Path(PROOF).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(PROOF) / f"{name}-{page.viewport_size['width']}.png"), full_page=True)

    # -----------------------------------------------------------------------------

    def test_lap_list_and_default_selection_come_from_the_backend(self):
        page = self.page("/sessions")
        row = page.locator("#inventory-list tbody tr", has_text="monza-hotlap")
        row.get_by_role("link", name="Choose laps").click()
        expect(page.locator("#lap-choice")).to_have_attribute("data-state", "ready")
        # The default is what the first analysis ran: fastest valid lap against the other valid laps.
        expect(page).to_have_url(f"{self.base}/analysis/{self.capture_id}?reference=2&compare=1,3")
        expect(page.locator('nav [aria-current="page"]')).to_have_text("Analysis")
        expect(page.locator("#lap-choice-summary")).to_have_text("4 laps · 3 eligible")
        expect(self.lap(page, 2).locator("td").first).to_have_text("0:03.000")
        excluded = self.lap(page, 4)
        expect(excluded.locator(".state-tag")).to_have_text("Excluded")
        expect(excluded).to_contain_text("The game marked this lap invalid")
        expect(excluded.locator("input")).to_have_count(2)
        for control in excluded.locator("input").all():
            expect(control).to_be_disabled()
        self.assertEqual((self.reference(page), self.compared(page)), ("2", [1, 3]))
        expect(page.locator("#lap-selection")).to_contain_text("Already analysed")
        expect(page.locator("#lap-run")).to_have_text("Show result")
        expect(page.locator("#lap-results li")).to_have_count(1)
        expect(page.locator("#lap-results li .tag")).to_have_text("Default")
        self.screenshot(page, "laps-default")
        page.goto(self.base + "/analysis")
        expect(page.locator("#lap-picker-list h3")).to_contain_text("monza-hotlap.f1cap")
        # Each result opens its charts directly; choosing other laps is a separate link.
        expect(page.locator("#lap-picker-list .result-links a")).to_have_attribute("href", re.compile(r"^/workspace/[0-9a-f]{64}$"))
        link = page.get_by_role("link", name="Choose laps for monza-hotlap.f1cap")
        self.assertEqual(page.locator("main :is(button, form, input, select):visible").count(), 0)
        link.click()
        expect(page.locator("#lap-choice")).to_have_attribute("data-state", "ready")
        comparison = self.lap(page, 3).get_by_role("checkbox")
        comparison.focus()
        page.keyboard.press("Space")
        expect(comparison).to_be_focused()
        expect(comparison).not_to_be_checked()
        self.assertEqual(self.posts, [])
        self.assert_clean()

    def test_rerun_with_a_new_reference_survives_refresh_and_equals_the_direct_api(self):
        page = self.chooser()
        self.lap(page, 3).get_by_role("radio").check()
        # The new reference can't also be compared with itself.
        expect(self.lap(page, 3).get_by_role("checkbox")).to_be_disabled()
        self.lap(page, 2).get_by_role("checkbox").check()
        self.assertEqual((self.reference(page), self.compared(page)), ("3", [1, 2]))
        expect(page).to_have_url(re.compile(r"\?reference=3&compare=1,2$"))
        expect(page.locator("#lap-selection")).to_contain_text("Not analysed yet")
        jobs = self.analyze_jobs()
        self.hold.touch()
        # Repeated clicks start one operation.
        page.locator("#lap-run").evaluate("button => { button.click(); button.click(); button.click(); }")
        expect(page.locator("#lap-job-title")).to_have_text("Analysing: Reference lap 3 · comparing laps 1 and 2")
        expect(page.locator("#lap-job-meta")).to_contain_text("Analysing laps")
        expect(page.locator("#lap-run")).to_be_disabled()
        self.screenshot(page, "laps-running")
        # Refresh never cancels and shows the same running operation.
        page.reload()
        expect(page.locator("#lap-job-title")).to_have_text("Analysing: Reference lap 3 · comparing laps 1 and 2")
        self.assertEqual((self.reference(page), self.compared(page)), ("3", [1, 2]))
        self.assertEqual(self.analyze_jobs(), jobs + 1)
        self.hold.unlink()
        expect(page.locator("#lap-message")).to_contain_text("Analysis ready.", timeout=20000)
        expect(page.locator("#lap-job")).to_be_hidden()
        expect(page.locator("#lap-results li")).to_have_count(2)
        expect(page.locator("#lap-run")).to_have_text("Show result")
        self.screenshot(page, "laps-ready")
        bundle_id = page.locator("#lap-message a").get_attribute("href").rsplit("/", 1)[1]
        self.assertNotEqual(bundle_id, self.first["bundle_id"])
        direct = self.root / "direct"
        write_analysis_bundle(analyze_capture(self.capture, motion="auto", session_policy="time-trial",
                                              reference_lap=3, comparison_laps=[1, 2]), direct)
        self.assertEqual(files(app_analysis.bundle_root(self.runtime) / bundle_id), files(direct))
        # Asking again for the same laps returns the existing result instead of another run.
        page.evaluate("""async ([capture, token]) => {
            await fetch(`/api/app/v1/captures/${capture}/analyze`, {method: "POST", headers: {
              "Content-Type": "application/json", "X-CSRF-Token": token},
              body: JSON.stringify({request_id: crypto.randomUUID().replaceAll("-", ""), reference_lap: 3,
                                    comparison_laps: [2, 1]})});
        }""", [self.capture_id, page.locator('meta[name="csrf-token"]').get_attribute("content")])
        self.assertEqual(self.analyze_jobs(), jobs + 1)
        page.locator("#lap-run").click()
        expect(page).to_have_url(f"{self.base}/workspace/{bundle_id}")
        self.assert_clean()

    def test_back_and_refresh_restore_the_selection_without_running_anything(self):
        page = self.chooser()
        self.lap(page, 1).get_by_role("radio").check()
        self.assertEqual((self.reference(page), self.compared(page)), ("1", [3]))
        page.reload()
        expect(page.locator("#lap-choice")).to_have_attribute("data-state", "ready")
        self.assertEqual((self.reference(page), self.compared(page)), ("1", [3]))
        page.go_back()
        expect(page).to_have_url(re.compile(r"\?reference=2&compare=1,3$"))
        expect(self.lap(page, 2).get_by_role("radio")).to_be_checked()
        self.assertEqual(self.compared(page), [1, 3])
        page.go_forward()
        expect(self.lap(page, 1).get_by_role("radio")).to_be_checked()
        page.locator("#lap-default").click()
        self.assertEqual((self.reference(page), self.compared(page)), ("2", [1, 3]))
        self.assertEqual(self.posts, [])
        self.assertEqual(self.analyze_jobs(), 1)
        self.assert_clean()

    def test_invalid_selections_are_explained_and_refused(self):
        page = self.chooser("?reference=4&compare=1")
        expect(page.locator("#lap-error")).to_contain_text(
            "Lap 4 can’t be the reference: The game marked this lap invalid")
        expect(page.locator("#lap-error")).to_contain_text("Showing the default laps instead.")
        expect(page).to_have_url(re.compile(r"\?reference=2&compare=1,3$"))
        self.screenshot(page, "laps-invalid-link")
        for query, text in (("?reference=2&compare=2", "can’t also be compared with itself"),
                            ("?reference=2&compare=", "no laps to compare"),
                            ("?reference=2&compare=9", "Lap 9 is not part of this recording"),
                            ("?reference=x&compare=1", "not valid")):
            page.goto(f"{self.base}/analysis/{self.capture_id}{query}")
            expect(page.locator("#lap-error")).to_contain_text(text)
        # Clearing every comparison lap disables running.
        for number in (1, 3):
            self.lap(page, number).get_by_role("checkbox").uncheck()
        expect(page.locator("#lap-run")).to_be_disabled()
        expect(page.locator("#lap-selection")).to_have_text("Choose at least one lap to compare with the reference.")
        # The server refuses what the page would never send.
        token = page.locator('meta[name="csrf-token"]').get_attribute("content")
        answers = page.evaluate("""async ([capture, token, bodies]) => Promise.all(bodies.map(async (body) => {
            const response = await fetch(`/api/app/v1/captures/${capture}/analyze`, {method: "POST", headers: {
              "Content-Type": "application/json", "X-CSRF-Token": token},
              body: JSON.stringify({request_id: crypto.randomUUID().replaceAll("-", ""), ...body})});
            return [response.status, (await response.json()).error.message];
        }))""", [self.capture_id, token, [{"reference_lap": 2, "comparison_laps": [2]},
                                          {"reference_lap": 4, "comparison_laps": [1]},
                                          {"reference_lap": 2, "comparison_laps": []}]])
        self.assertEqual([status for status, _ in answers], [422, 422, 422])
        self.assertIn("can't also be compared with itself", answers[0][1])
        self.assertIn("Lap 4 can't be the reference", answers[1][1])
        self.assertEqual(self.analyze_jobs(), 1)
        unknown = self.page("/analysis/" + "f" * 32)
        expect(unknown.locator("#lap-choice")).to_have_attribute("data-state", "error")
        expect(unknown.locator("#lap-message")).to_contain_text("Recording not found.")
        # The only console errors are the refused responses themselves (3 x 422, 1 x 404).
        self.assertEqual(sorted(re.findall(r"status of (\d+)", " ".join(self.errors))), ["404", "422", "422", "422"])
        self.assertEqual(len(self.errors), 4, self.errors)
        self.assertEqual(self.external, [])

    def test_narrow_layout_has_no_horizontal_overflow(self):
        page = self.chooser()
        page.set_viewport_size({"width": 390, "height": 844})
        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        self.assertLessEqual(overflow, 0)
        # Every column, including Compare, fits without scrolling the lap table sideways,
        # and no cell's content spills out of its cell.
        wrap = page.locator("#lap-form .table-wrap")
        self.assertLessEqual(wrap.evaluate("node => node.scrollWidth - node.clientWidth"), 0)
        spill = "[...document.querySelectorAll('.lap-table th, .lap-table td')].filter(c => c.scrollWidth > c.clientWidth + 1).length"
        self.assertEqual(page.evaluate(spill), 0)
        # Font metrics differ between systems (CI's Linux monospace is wider): with deliberately
        # wider text the table still never scrolls sideways.
        cells = "document.querySelectorAll('.lap-table th, .lap-table td')"
        page.evaluate(f"{cells}.forEach(cell => {{ cell.style.letterSpacing = '.08em'; }})")
        self.assertLessEqual(wrap.evaluate("node => node.scrollWidth - node.clientWidth"), 0)
        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        self.assertLessEqual(overflow, 0)
        page.evaluate(f"{cells}.forEach(cell => {{ cell.style.letterSpacing = ''; }})")
        expect(page.locator("#lap-run")).to_be_visible()
        self.lap(page, 3).get_by_role("radio").check()
        self.screenshot(page, "laps-narrow")
        self.assert_clean()


if __name__ == "__main__":
    unittest.main()
