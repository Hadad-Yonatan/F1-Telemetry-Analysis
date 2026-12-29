"""Real Chromium checks of the telemetry workspace: the sandboxed report with app controls around it."""

import json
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

from browser_tests.test_report_browser import browser_result
from f1_telemetry import app_analysis
from f1_telemetry.analysis_output import write_analysis_bundle
from f1_telemetry.app_runtime import TERMINAL, RecordingRuntime
from f1_telemetry.capture_format import CaptureWriter
from f1_telemetry.library import import_bundles
from f1_telemetry.local_app import create_app
from tests.test_app_lap_selection import write_laps
from tests.test_app_runtime import free_port, wait_for

# Optional: save layout screenshots for manual review (never written by default).
PROOF = os.environ.get("WORKSPACE_SCREENSHOT_DIR")
FRAME = "#workspace-frame"


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


class WorkspaceBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="t7-workspace-browser-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        holding = patch.dict(os.environ, {app_analysis.TEST_HOLD_ENV: str(self.root / "hold")})
        holding.start()
        self.addCleanup(holding.stop)
        self.runtime = RecordingRuntime(self.root / "data", udp_port=free_port(), connection_timeout=5)
        app = create_app(self.runtime)
        self.server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.stop_app)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.errors, self.external, self.frame_requests = [], [], []
        write_laps(self.runtime.captures / "monza-hotlap.f1cap")
        self.capture_id, self.bundle_id = self.first_analysis(app)

    def first_analysis(self, app):
        """Verify and analyse once through the API, as Sessions would."""
        client = app.test_client()
        token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/sessions").text)[1]
        headers = {"Origin": "http://localhost", "X-CSRF-Token": token}
        capture_id = client.get("/api/app/v1/captures").json["data"]["captures"][0]["id"]
        for action in ("verify", "analyze"):
            job = client.post(f"/api/app/v1/captures/{capture_id}/{action}", headers=headers,
                              json={"request_id": uuid.uuid4().hex}).json["data"]["job"]
            final = wait_for(lambda: (now := client.get(f"/api/app/v1/jobs/{job['id']}").json["data"]["job"])
                             and now["state"] in TERMINAL and now, timeout=20)
        self.assertEqual(final["state"], "ready", final)
        return capture_id, final["bundle_id"]

    def motion_bundle(self):
        """A library result with motion and a track map (imported, not produced by this app)."""
        capture = self.root / "motion.f1cap"
        with CaptureWriter(capture, created_unix_ns=123_456_789):
            pass
        bundle = self.root / "motion-bundle"
        write_analysis_bundle(browser_result(capture), bundle)
        import_bundles(self.runtime.library_database, [bundle])
        return json.loads((bundle / "bundle.json").read_text())["bundle_id"]

    def stop_app(self):
        self.server.shutdown()
        self.server.server_close()
        self.runtime.close()

    def page(self, path, width=1440, height=900):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("console", lambda message: self.errors.append(message.text) if message.type == "error" else None)
        page.on("request", lambda request: self.track(page, request))
        page.goto(self.base + path)
        return page

    def track(self, page, request):
        if not request.url.startswith(self.base):
            self.external.append(request.url)
        if request.frame != page.main_frame:
            self.frame_requests.append((request.method, request.url))

    def frame(self, page):
        frame = page.frame_locator(FRAME)
        expect(frame.locator(".telemetry-chart").first).to_be_attached()
        return frame

    def report_frame(self, page):
        return next(frame for frame in page.frames if frame != page.main_frame)

    def assert_charts_in_view(self, page):
        """The report scrolled its own frame to the charts, not back to the top."""
        frame = self.report_frame(page)
        frame.wait_for_function("""() => {
            const top = document.getElementById("charts-heading").getBoundingClientRect().top;
            return window.scrollY > 0 && top > -2 && top < window.innerHeight / 2;
        }""", timeout=5000)
        # Still there once any late scroll settles, and the fragment is cleared.
        page.wait_for_timeout(300)
        position = frame.evaluate("""() => ({scrollY: window.scrollY, hash: location.hash,
            top: document.getElementById("charts-heading").getBoundingClientRect().top,
            height: window.innerHeight})""")
        self.assertGreater(position["scrollY"], 0, position)
        self.assertGreater(position["top"], -2, position)  # sub-pixel rounding
        self.assertLess(position["top"], position["height"] / 2, position)
        self.assertIn(position["hash"], ("", "#"), position)

    def assert_clean(self, page, width):
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
        self.assertEqual(self.errors, [])
        self.assertEqual(self.external, [])
        # The frame loaded the verified report and nothing else: no API, no other origin.
        self.assertTrue(self.frame_requests)
        for method, url in self.frame_requests:
            self.assertEqual(method, "GET")
            self.assertRegex(url, re.escape(self.base) + r"/artifacts/[0-9a-f]{64}/report\.html\?embed=1$")

    def screenshot(self, page, name):
        if PROOF:
            Path(PROOF).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(PROOF) / f"task07-{name}.png"), full_page=True)

    def test_lap_selection_opens_the_workspace_with_the_bundle_values(self):
        page = self.page(f"/analysis/{self.capture_id}")
        expect(page.locator("#lap-choice")).to_have_attribute("data-state", "ready")
        page.locator("#lap-results").get_by_role("link").first.click()
        expect(page).to_have_url(f"{self.base}/workspace/{self.bundle_id}")
        expect(page.get_by_role("heading", level=1)).to_have_text("monza-hotlap.f1cap")
        expect(page.locator("#workspace-identity")).to_have_text("Track 98 · reference lap 2 against laps 1 and 3.")
        frame = self.frame(page)
        document = json.loads((app_analysis.bundle_root(self.runtime) / self.bundle_id / "analysis.json").read_text())
        options = frame.get_by_role("combobox", name="Comparison lap").locator("option")
        expect(options).to_have_count(len(document["comparisons"]))
        for index, comparison in enumerate(document["comparisons"]):
            delta = f"{comparison['official_delta_s']:+.3f} s"
            lap = comparison["comparison_lap"]
            # Outside the frame (app) and inside it (report) show the bundle's own value.
            expect(page.locator(f'#workspace-facts tr[data-lap="{lap}"] [data-delta]')).to_have_text(delta)
            expect(options.nth(index)).to_have_text(f"Lap {lap} ({delta})")
        shown = int(frame.get_by_role("combobox", name="Comparison lap").input_value())
        selected = next(item for item in document["comparisons"] if item["comparison_lap"] == shown)
        expect(frame.locator("#delta-summary")).to_contain_text(f"Official{selected['official_delta_s']:+.3f} s")
        # This recording has no motion packets: the workspace says so instead of hiding the map.
        expect(page.locator("#workspace-motion")).to_contain_text("Track map unavailable")
        expect(page.locator("#workspace-corners")).to_contain_text("labelled by distance in metres")
        change = page.get_by_role("link", name="Change laps")
        expect(change).to_have_attribute("href", f"/analysis/{self.capture_id}?reference=2&compare=1,3")
        with page.expect_download() as download:
            page.get_by_role("link", name="Download offline report").click()
        saved = self.root / "offline-report.html"
        download.value.save_as(saved)
        self.assertEqual(saved.read_bytes(),
                         (app_analysis.bundle_root(self.runtime) / self.bundle_id / "report.html").read_bytes())
        change.click()
        expect(page.locator("#lap-choice")).to_have_attribute("data-state", "ready")
        self.assertEqual(page.evaluate("document.querySelector('#lap-rows input[name=reference]:checked').value"), "2")
        self.assertEqual(self.errors + self.external, [])

    def test_map_charts_regions_and_reset_share_one_distance(self):
        bundle_id = self.motion_bundle()
        page = self.page(f"/workspace/{bundle_id}", 1280, 800)
        expect(page.locator("#workspace-motion")).to_have_count(0)  # only a missing map needs saying
        expect(page.get_by_role("link", name="Change laps")).to_have_count(0)
        frame = self.frame(page)
        charts = frame.get_by_label("Synchronized telemetry charts")
        track_map = frame.get_by_role("img", name="Track map.")
        track_map.press("ArrowRight")
        expect(charts).to_have_attribute("data-cursor-distance", "1.000")
        expect(track_map).to_have_attribute("data-cursor-distance", "1.000")
        frame.get_by_role("combobox", name="Comparison lap").select_option("5")
        expect(track_map).to_have_attribute("data-comparison-lap", "5")
        frame.locator('button[data-region-index="0"]').click()
        for item in (charts, track_map):
            expect(item).to_have_attribute("data-range-start", "100.000")
            expect(item).to_have_attribute("data-range-end", "350.000")
        expect(track_map).to_have_attribute("data-cursor-distance", "200.000")
        frame.get_by_role("button", name="Reset view").click()
        expect(charts).to_have_attribute("data-range-start", "0.000")
        expect(track_map).to_have_attribute("data-range-end", "500.000")
        self.screenshot(page, "workspace-1280-motion")
        self.assert_clean(page, 1280)

    def test_frame_is_isolated_from_the_app(self):
        responses = {}
        page = self.page("/", 1440, 900)
        page.on("response", lambda response: responses.setdefault(response.url.split("?")[0], response))
        page.goto(f"{self.base}/workspace/{self.bundle_id}")
        self.frame(page)
        iframe = page.locator(FRAME)
        self.assertEqual(iframe.get_attribute("sandbox"), "allow-scripts allow-downloads")
        self.assertEqual(page.locator('meta[name="csrf-token"]').count(), 0)
        policy = responses[f"{self.base}/artifacts/{self.bundle_id}/report.html"].headers["content-security-policy"]
        self.assertTrue(policy.startswith("sandbox allow-scripts allow-downloads;"), policy)
        self.assertIn("connect-src 'none'", policy)
        self.assertIn("frame-src 'self'", responses[f"{self.base}/workspace/{self.bundle_id}"].headers["content-security-policy"])
        before = self.runtime.status()
        outcome = self.report_frame(page).evaluate("""async () => {
            const result = {origin: window.origin, cookie: null, parent: "readable", api: [], external: "sent"};
            try { result.cookie = document.cookie; } catch (error) { result.cookie = "blocked"; }
            try { parent.document.querySelector("meta"); } catch (error) { result.parent = "blocked"; }
            for (const [method, path] of [["GET", "/api/app/v1/status"], ["POST", "/api/app/v1/record"]]) {
              try {
                const response = await fetch(path, {method, credentials: "include",
                  headers: {"Content-Type": "application/json"}, body: method === "POST" ? "{}" : undefined});
                result.api.push(response.status);
              } catch (error) { result.api.push("blocked"); }
            }
            try { await fetch("https://example.com/", {mode: "no-cors"}); } catch (error) { result.external = "blocked"; }
            return result;
        }""")
        self.assertEqual(outcome, {"origin": "null", "cookie": "blocked", "parent": "blocked",
                                   "api": ["blocked", "blocked"], "external": "blocked"})
        self.assertEqual(self.runtime.status(), before)
        self.errors[:] = [error for error in self.errors if "Content Security Policy" not in error
                          and "connect-src" not in error]
        self.assert_clean(page, 1440)

    def test_keyboard_reaches_controls_then_the_report_at_every_width(self):
        for width, height in ((1440, 900), (1280, 800), (390, 844)):
            with self.subTest(width=width):
                page = self.page(f"/workspace/{self.bundle_id}", width, height)
                frame = self.frame(page)
                self.screenshot(page, f"workspace-{width}x{height}-initial")
                for name in ("Back to session", "Change laps", "Download offline report"):
                    expect(page.get_by_role("link", name=name)).to_be_visible()
                page.get_by_role("link", name="Back to session").focus()
                order = []
                for _ in range(12):
                    page.keyboard.press("Tab")
                    focused = page.evaluate("document.activeElement.id || document.activeElement.textContent.trim()")
                    order.append(focused)
                    if focused == "workspace-frame":
                        break
                self.assertEqual(order[:2], ["Change laps", "Download offline report"])
                self.assertEqual(order[-1], "workspace-frame", order)
                # Inside the frame, the report's own keyboard controls drive the shared cursor.
                charts = frame.get_by_label("Synchronized telemetry charts")
                charts.focus()
                page.keyboard.press("ArrowRight")
                expect(charts).to_have_attribute("data-cursor-distance", re.compile(r"^\d+\.\d{3}$"))
                page.keyboard.press("End")
                end = charts.get_attribute("data-cursor-distance")
                page.keyboard.press("Home")
                expect(charts).to_have_attribute("data-cursor-distance", "0.000")
                self.assertNotEqual(end, "0.000")
                # The canonical lap values fit without a hidden scroll at every width.
                for table in page.locator("#workspace-facts .scroll").all():
                    self.assertTrue(table.evaluate("node => node.scrollWidth <= node.clientWidth"))
                box = page.locator(FRAME).bounding_box()
                self.assertLessEqual(box["x"] + box["width"], width)
                self.screenshot(page, f"workspace-{width}x{height}")
                self.assert_clean(page, width)


    def task08_screenshot(self, page, name):
        if PROOF:
            Path(PROOF).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(PROOF) / f"task08-{name}.png"), full_page=True)

    def test_ranked_region_links_show_the_chart_range_in_the_report(self):
        bundle_id = self.motion_bundle()
        page = self.page(f"/workspace/{bundle_id}", 1440, 900)
        frame = self.frame(page)
        charts = frame.get_by_label("Synchronized telemetry charts")
        select = frame.get_by_role("combobox", name="Comparison lap")
        self.assertNotEqual(select.input_value(), "5")
        history = page.evaluate("history.length")
        link = page.locator('section[data-comparison-lap="5"] li[data-region-index="0"] a[data-chart-link]')
        expect(link).to_have_text("Show on charts")
        link.click()
        # The report switches to that comparison and zooms to the region's chart range.
        expect(select).to_have_value("5")
        expect(charts).to_have_attribute("data-range-start", "100.000")
        expect(charts).to_have_attribute("data-range-end", "350.000")
        expect(charts).to_have_attribute("data-cursor-distance", "200.000")
        expect(frame.locator('.region-item.selected')).to_have_attribute("data-region-index", "0")
        self.assert_charts_in_view(page)
        # The charts sit beside the list, so the reader keeps their place in it.
        expect(link).to_be_focused()
        expect(link).to_have_attribute("aria-current", "true")
        self.assertEqual(page.evaluate("history.length"), history)
        # After the view changes, the same link works again, from the keyboard too.
        frame.get_by_role("button", name="Reset view").click()
        expect(charts).to_have_attribute("data-range-start", "0.000")
        self.report_frame(page).evaluate("window.scrollTo(0, 0)")
        link.focus()
        page.keyboard.press("Enter")
        expect(charts).to_have_attribute("data-range-start", "100.000")
        expect(charts).to_have_attribute("data-range-end", "350.000")
        self.assert_charts_in_view(page)
        self.task08_screenshot(page, "workspace-1440x900-region-link")
        # Fragment navigation only: the frame fetched the verified report once and nothing else.
        self.assertEqual(len(self.frame_requests), 1)
        self.assert_clean(page, 1440)

    def test_stacked_layout_moves_focus_to_the_charts_and_keeps_times_whole(self):
        page = self.page(f"/workspace/{self.motion_bundle()}", 390, 844)
        link = page.locator('section[data-comparison-lap="5"] li[data-region-index="0"] a[data-chart-link]')
        link.click()
        expect(self.frame(page).get_by_label("Synchronized telemetry charts")).to_have_attribute("data-range-start", "100.000")
        # The list has scrolled away, so focus goes with the reader.
        self.assertEqual(page.evaluate("document.activeElement.id"), "workspace-frame")
        broken = page.evaluate("""() => [...document.querySelectorAll('.workspace-laps td.num')].filter((cell) => {
            const range = document.createRange(); range.selectNodeContents(cell);
            return new Set([...range.getClientRects()].map((box) => Math.round(box.top))).size > 2;
        }).length""")
        self.assertEqual(broken, 0)
        self.assert_clean(page, 390)

    def test_links_work_without_the_workspace_script(self):
        bundle_id = self.motion_bundle()
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        self.addCleanup(context.close)
        page = context.new_page()
        page.route("**/library_assets/workspace.js", lambda route: route.abort())
        page.goto(f"{self.base}/workspace/{bundle_id}")
        frame = page.frame_locator(FRAME)
        expect(frame.locator(".telemetry-chart").first).to_be_attached()
        page.locator('section[data-comparison-lap="5"] li[data-region-index="0"] a[data-chart-link]').click()
        charts = frame.get_by_label("Synchronized telemetry charts")
        expect(frame.get_by_role("combobox", name="Comparison lap")).to_have_value("5")
        expect(charts).to_have_attribute("data-range-start", "100.000")
        self.assert_charts_in_view(page)
        expect(page).to_have_url(f"{self.base}/workspace/{bundle_id}")

    def test_links_scroll_to_the_charts_when_the_frame_cannot_rewrite_its_url(self):
        # Some browsers refuse history.replaceState in an opaque-origin frame; the report falls back
        # to an empty fragment and must still land on the charts, not the top of the report.
        bundle_id = self.motion_bundle()
        context = self.browser.new_context(viewport={"width": 390, "height": 844})
        self.addCleanup(context.close)
        context.add_init_script(
            'history.replaceState = () => { throw new DOMException("refused", "SecurityError"); };')
        page = context.new_page()
        page.goto(f"{self.base}/workspace/{bundle_id}")
        frame = page.frame_locator(FRAME)
        expect(frame.locator(".telemetry-chart").first).to_be_attached()
        page.locator('section[data-comparison-lap="5"] li[data-region-index="0"] a[data-chart-link]').click()
        expect(frame.get_by_label("Synchronized telemetry charts")).to_have_attribute("data-range-start", "100.000")
        self.assert_charts_in_view(page)
        self.assertEqual(self.report_frame(page).evaluate("location.hash"), "")

    def test_a_chart_link_opened_on_its_own_shows_the_report_not_a_download(self):
        # Cmd-click or a typed URL opens the link as a top-level page: the sandboxed report renders there.
        bundle_id = self.motion_bundle()
        page = self.page(f"/workspace/{bundle_id}", 1440, 900)
        href = page.locator('section[data-comparison-lap="5"] li[data-region-index="0"] a[data-chart-link]').get_attribute("href")
        report = page.context.new_page()
        downloads = []
        report.on("download", lambda download: downloads.append(download.suggested_filename))
        response = report.goto(self.base + href)
        self.assertNotIn("content-disposition", response.headers)
        self.assertTrue(response.headers["content-security-policy"].startswith("sandbox allow-scripts allow-downloads;"))
        charts = report.get_by_label("Synchronized telemetry charts")
        expect(charts).to_have_attribute("data-range-start", "100.000")
        expect(report.get_by_role("combobox", name="Comparison lap")).to_have_value("5")
        self.assertEqual(report.evaluate("window.origin"), "null")
        report.wait_for_function("""() => window.scrollY > 0
            && Math.abs(document.getElementById("charts-heading").getBoundingClientRect().top) < 2""")
        self.assertEqual(downloads, [])
        self.assertEqual(self.errors, [])
        self.assertEqual(self.external, [])

    def test_findings_and_evidence_fit_and_disclose_by_keyboard(self):
        for width, height in ((1440, 900), (390, 844)):
            with self.subTest(width=width):
                page = self.page(f"/workspace/{self.bundle_id}", width, height)
                self.frame(page)
                expect(page.get_by_role("heading", name="Where time was lost")).to_be_visible()
                summary = page.locator("#consistency > summary")
                summary.focus()
                page.keyboard.press("Enter")
                expect(page.locator("#consistency")).to_have_attribute("open", "")
                expect(page.locator("#consistency-laps")).to_be_visible()
                for details in page.locator("details").all():
                    details.evaluate("node => { node.open = true; }")
                # Every evidence table fits its width: no hidden horizontal scroll, even at 390 px.
                for scroll in page.locator("#workspace-findings .scroll, #workspace-evidence .scroll").all():
                    self.assertTrue(scroll.evaluate("node => node.scrollWidth <= node.clientWidth"))
                self.task08_screenshot(page, f"workspace-{width}x{height}-evidence-open")
                self.assert_clean(page, width)


if __name__ == "__main__":
    unittest.main()
