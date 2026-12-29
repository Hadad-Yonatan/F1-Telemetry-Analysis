"""Real Chromium checks of the analysis page: losses, linked charts and the track map."""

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
PLOTS = ".charts__plots"
SIZES = ((1440, 900), (834, 1112), (390, 844))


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
        self.errors, self.external = [], []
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
        page.on("request", self.track)
        page.goto(self.base + path)
        return page

    def track(self, request):
        if not request.url.startswith(self.base):
            self.external.append(request.url)

    def analysis(self, path=None, width=1440, height=900):
        page = self.page(path or f"/workspace/{self.bundle_id}", width, height)
        self.drawn(page)
        return page

    def drawn(self, page):
        expect(page.locator(".chart path.line--lap")).to_have_count(5)

    def readings(self, page):
        return {name: page.locator(f'.chart[data-channel="{name}"] .chart__reading').inner_text().split("\n")
                for name in ("delta_s", "speed_kph", "throttle", "brake", "gear")}

    def report_frame(self, page):
        return next(frame for frame in page.frames if frame != page.main_frame)

    def assert_clean(self, page):
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth"), 0)
        self.assertEqual(self.errors, [])
        self.assertEqual(self.external, [])

    def screenshot(self, page, name):
        if PROOF:
            Path(PROOF).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(PROOF) / f"{name}.png"), full_page=True)

    def test_choosing_laps_opens_the_charts_with_the_bundle_values(self):
        page = self.page(f"/analysis/{self.capture_id}")
        expect(page.locator("#lap-choice")).to_have_attribute("data-state", "ready")
        page.locator("#lap-results").get_by_role("link").first.click()
        expect(page).to_have_url(f"{self.base}/workspace/{self.bundle_id}")
        expect(page.get_by_role("heading", level=1)).to_have_text("monza-hotlap")
        document = json.loads((app_analysis.bundle_root(self.runtime) / self.bundle_id / "analysis.json").read_text())
        for comparison in sorted(document["comparisons"], key=lambda item: item["comparison_lap"]):
            lap = comparison["comparison_lap"]
            page.locator(f'#workspace-laps a[data-lap="{lap}"]').click()
            tab = page.locator('#workspace-laps a[aria-current="page"]')
            expect(tab).to_have_text(f"Lap {lap} {comparison['official_delta_s']:+.3f} s")
            self.drawn(page)
            # The reading at the end of the lap is the analysis's own last value.
            stored = page.request.get(f"{self.base}/api/app/v1/workspace/{self.bundle_id}/traces?lap={lap}").json()["data"]
            page.locator(PLOTS).focus()
            page.keyboard.press("End")
            readings = self.readings(page)
            self.assertEqual(readings["delta_s"], [f"{stored['comparison']['delta_s'][-1]:+.3f} s".replace("-", "−")])
            self.assertEqual(readings["speed_kph"], [f"{stored['reference']['speed_kph'][-1]:.0f}",
                                                     f"{stored['comparison']['speed_kph'][-1]:.0f} km/h"])
        self.assert_clean(page)

    def test_a_loss_zooms_every_chart_and_the_stretch_survives_a_lap_change(self):
        bundle_id = self.motion_bundle()  # a 500 m lap losing time between 200 and 250 m
        for width, height in SIZES:
            with self.subTest(width=width):
                page = self.analysis(f"/workspace/{bundle_id}", width, height)
                expect(page.locator("#full-lap")).to_be_hidden()
                loss = page.locator(".loss").first
                loss.locator("summary").focus()
                page.keyboard.press("Enter")
                expect(loss).to_have_attribute("open", "")
                expect(page).to_have_url(re.compile(r"#m=\d+-\d+$"))
                expect(page.locator("#full-lap")).to_be_visible()
                expect(page.locator("rect.band--on")).to_have_count(5)
                expect(page.locator(PLOTS)).to_be_in_viewport()
                start, end = map(int, page.url.split("#m=")[1].split("-"))
                self.assertLessEqual(start, float(loss.get_attribute("data-start")))
                self.assertGreaterEqual(end, float(loss.get_attribute("data-end")))
                slider = page.locator(PLOTS)
                self.assertEqual((slider.get_attribute("aria-valuemin"), slider.get_attribute("aria-valuemax")), (str(start), str(end)))
                self.screenshot(page, f"analysis-loss-{width}")
                # The same stretch on the other lap, then the whole lap again.
                page.locator("#workspace-laps a:not([aria-current])").first.click()
                expect(page).to_have_url(re.compile(rf"\?lap=\d+#m={start}-{end}$"))
                self.drawn(page)
                expect(page.locator("#full-lap")).to_be_visible()
                page.locator("#full-lap").click()
                expect(page.locator("#full-lap")).to_be_hidden()
                expect(page.locator(PLOTS)).to_be_focused()
                self.assertNotIn("#", page.url)
                self.assert_clean(page)

    def test_one_position_is_read_on_every_chart(self):
        page = self.analysis()
        slider = page.locator(PLOTS)
        box = slider.bounding_box()
        self.assertEqual(self.readings(page)["speed_kph"], [""])
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + 150)
        self.assertTrue(all(text != [""] for text in self.readings(page).values()))
        self.assertEqual(len({mark.get_attribute("x1") for mark in page.locator("line.cursor").all()}), 1)
        # Dragging picks a stretch; Escape gives the lap back.
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] / 2 + 150, box["y"] + 150, steps=4)
        page.mouse.up()
        expect(page).to_have_url(re.compile(r"#m=\d+-\d+$"))
        slider.focus()
        page.keyboard.press("Home")
        before = int(slider.get_attribute("aria-valuenow"))
        page.keyboard.press("Shift+ArrowRight")
        self.assertGreater(int(slider.get_attribute("aria-valuenow")), before)
        self.assertRegex(slider.get_attribute("aria-valuetext"), r"^\d+ metres, time lost .+ seconds, speed \d+ against \d+ km/h$")
        page.keyboard.press("Escape")
        expect(page.locator("#full-lap")).to_be_hidden()
        self.assert_clean(page)

    def test_the_track_map_is_drawn_as_seen_from_above(self):
        # The fixture drives due east: on a map that is left to right, with nothing mirrored.
        page = self.analysis(f"/workspace/{self.motion_bundle()}")
        track = page.get_by_role("img", name="Track map")
        expect(track).to_be_visible()
        points = track.locator("path.line--reference").evaluate(
            "path => [0, path.getTotalLength()].map(at => { const p = path.getPointAtLength(at); return [p.x, p.y]; })")
        self.assertAlmostEqual(points[0][0], 0, delta=1)
        self.assertGreater(points[1][0], 400)
        self.assertAlmostEqual(points[1][1], points[0][1], delta=1)
        page.locator(PLOTS).focus()
        page.keyboard.press("End")
        expect(track.locator(".map__dot")).to_have_attribute("d", re.compile(r"^M\d"))
        self.assert_clean(page)

    def test_charts_that_cannot_load_say_so_and_can_be_retried(self):
        context = self.browser.new_context()
        self.addCleanup(context.close)
        page = context.new_page()
        page.route("**/traces?*", lambda route: route.abort())
        page.goto(f"{self.base}/workspace/{self.bundle_id}")
        expect(page.locator("#charts-status")).to_contain_text("Can’t reach the local app.")
        page.unroute("**/traces?*")
        page.route("**/traces?*", lambda route: route.fulfill(status=404, content_type="application/json", body=json.dumps(
            {"schema_version": 1, "error": {"status": 404, "message": "This analysis holds no chart data."}})))
        page.get_by_role("button", name="Try again").click()
        expect(page.locator("#charts-status")).to_contain_text("This analysis holds no chart data.")
        page.unroute("**/traces?*")
        page.get_by_role("button", name="Try again").click()
        self.drawn(page)

    def test_keyboard_order_and_the_menu(self):
        page = self.analysis()
        page.get_by_role("link", name="Change laps").focus()
        page.keyboard.press("Tab")
        expect(page.locator(".menu > summary")).to_be_focused()
        expect(page.get_by_role("link", name="Download report")).to_be_hidden()
        page.keyboard.press("Enter")
        expect(page.get_by_role("link", name="All lap data")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.get_by_role("link", name="All lap data")).to_be_hidden()
        for selector in ("#workspace-laps a", "#workspace-laps a", ".loss > summary", PLOTS):
            page.keyboard.press("Tab")
            self.assertTrue(page.evaluate("selector => document.activeElement.matches(selector)", selector), selector)
        self.assert_clean(page)

    def test_frame_is_isolated_from_the_app(self):
        responses = {}
        page = self.page("/", 1440, 900)
        page.on("response", lambda response: responses.setdefault(response.url.split("?")[0], response))
        page.goto(f"{self.base}/reports/{self.bundle_id}")
        iframe = page.locator("iframe.report-frame")
        expect(iframe.content_frame.locator(".telemetry-chart").first).to_be_attached()
        self.assertEqual(iframe.get_attribute("sandbox"), "allow-scripts allow-downloads")
        self.assertEqual(page.locator('meta[name="csrf-token"]').count(), 0)
        policy = responses[f"{self.base}/artifacts/{self.bundle_id}/report.html"].headers["content-security-policy"]
        self.assertTrue(policy.startswith("sandbox allow-scripts allow-downloads;"), policy)
        self.assertIn("connect-src 'none'", policy)
        self.assertIn("frame-src 'self'", responses[f"{self.base}/reports/{self.bundle_id}"].headers["content-security-policy"])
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
        self.assert_clean(page)


if __name__ == "__main__":
    unittest.main()
