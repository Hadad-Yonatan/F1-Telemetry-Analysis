"""Real Chromium journey across every main page: consistent states, focus, motion and layout.

Set F1_TELEMETRY_FINAL_UI_SCREENSHOTS to a directory to save full-page screenshots of
Record, Sessions, Analysis, Choose laps and Workspace at 1440x900, 1280x800 and 390x844.
"""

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

from f1_telemetry import app_analysis
from f1_telemetry.app_runtime import TERMINAL, RecordingRuntime
from f1_telemetry.local_app import create_app
from tests.test_app_lap_selection import write_laps
from tests.test_app_runtime import free_port, wait_for

SIZES = ((1440, 900), (1280, 800), (390, 844))
SCREENSHOTS = os.environ.get("F1_TELEMETRY_FINAL_UI_SCREENSHOTS")


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


class FinalUiBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="t10-final-ui-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        holding = patch.dict(os.environ, {app_analysis.TEST_HOLD_ENV: str(self.root / "hold")})
        holding.start()
        self.addCleanup(holding.stop)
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

    def page(self, width=1440, height=900, reduced_motion="no-preference"):
        context = self.browser.new_context(viewport={"width": width, "height": height}, reduced_motion=reduced_motion)
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("console", lambda message: self.errors.append(message.text) if message.type == "error" else None)
        page.on("request", lambda request: None if request.url.startswith(self.base) else self.external.append(request.url))
        return page

    def client_headers(self, client):
        token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/sessions").text)[1]
        return {"Origin": "http://localhost", "X-CSRF-Token": token}

    def run_job(self, client, headers, capture_id, action):
        job = client.post(f"/api/app/v1/captures/{capture_id}/{action}", headers=headers,
                          json={"request_id": uuid.uuid4().hex}).json["data"]["job"]
        return wait_for(lambda: (now := client.get(f"/api/app/v1/jobs/{job['id']}").json["data"]["job"])
                        and now["state"] in TERMINAL and now, timeout=20)

    def analysed(self):
        """One verified and analysed recording, produced through the app API as Sessions would."""
        write_laps(self.runtime.captures / "monza-hotlap.f1cap")
        client = self.app.test_client()
        headers = self.client_headers(client)
        capture_id = client.get("/api/app/v1/captures").json["data"]["captures"][0]["id"]
        for action in ("verify", "analyze"):
            final = self.run_job(client, headers, capture_id, action)
        self.assertEqual(final["state"], "ready", final)
        return capture_id, final["bundle_id"]

    def screenshot(self, page, name, width):
        if SCREENSHOTS:
            Path(SCREENSHOTS).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(SCREENSHOTS) / f"task10-{name}-{width}.png"), full_page=True)

    def assert_clean(self, page, width):
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
        self.assertEqual([error for error in self.errors if "Failed to load resource" not in error], [])
        self.assertEqual(self.external, [])

    def test_every_main_page_at_three_sizes(self):
        capture_id, bundle_id = self.analysed()
        pages = (("record", "/", "Record a Time Trial"), ("sessions", "/sessions", "Sessions"),
                 ("analysis", "/analysis", "Analysis"), ("choose-laps", f"/analysis/{capture_id}", None),
                 ("workspace", f"/workspace/{bundle_id}", "monza-hotlap.f1cap"))
        for width, height in SIZES:
            for name, path, heading in pages:
                with self.subTest(width=width, page=name):
                    page = self.page(width, height)
                    page.goto(self.base + path)
                    if heading:
                        expect(page.get_by_role("heading", level=1)).to_have_text(heading)
                    if name == "sessions":
                        expect(page.locator("#inventory")).to_have_attribute("data-state", re.compile("ready|empty"))
                    if name == "analysis":
                        expect(page.locator("#lap-picker")).not_to_have_attribute("data-state", "loading")
                    if name == "choose-laps":
                        expect(page.locator("#lap-choice")).to_have_attribute("data-state", "ready")
                    if name == "workspace":
                        expect(page.frame_locator("#workspace-frame").locator(".telemetry-chart").first).to_be_visible()
                    if name in ("choose-laps", "workspace", "analysis"):
                        # Channel legends use the same names wherever they appear.
                        legend = page.locator(".channel-key").first
                        expect(legend.locator(".channel--reference")).to_contain_text("Reference lap")
                        expect(legend.locator(".channel--comparison")).to_contain_text("Comparison lap")
                    page.wait_for_load_state("networkidle")
                    self.screenshot(page, name, width)
                    if name == "workspace" and SCREENSHOTS:
                        # Full-page captures leave the isolated report frame blank; show it in the viewport too.
                        page.locator("#workspace-frame").scroll_into_view_if_needed()
                        page.screenshot(path=str(Path(SCREENSHOTS) / f"task10-workspace-frame-{width}.png"))
                    self.assert_clean(page, width)

    def test_keyboard_focus_is_visible_and_reduced_motion_stills_every_page(self):
        capture_id, bundle_id = self.analysed()
        for path in ("/", "/sessions", "/analysis", f"/analysis/{capture_id}", f"/workspace/{bundle_id}", "/missing"):
            with self.subTest(path=path):
                page = self.page(reduced_motion="reduce")
                page.goto(self.base + path)
                page.wait_for_load_state("networkidle")
                for _ in range(3):
                    page.keyboard.press("Tab")
                    outline = page.evaluate("""() => { const style = getComputedStyle(document.activeElement);
                        return [style.outlineStyle, parseFloat(style.outlineWidth)]; }""")
                    self.assertNotEqual(outline[0], "none", path)
                    self.assertGreaterEqual(outline[1], 2, path)
                moving = page.evaluate("""() => [...document.querySelectorAll("*")].filter((element) => {
                    const style = getComputedStyle(element);
                    return style.animationName !== "none"
                        || style.transitionDuration.split(",").some((value) => parseFloat(value) > 0);
                }).map((element) => element.tagName + "." + element.className)""")
                self.assertEqual(moving, [], path)
                self.assert_clean(page, 1440)

    def test_index_rebuild_on_sessions_has_its_own_words_then_refreshes_the_list(self):
        write_laps(self.runtime.captures / "monza-hotlap.f1cap")
        client = self.app.test_client()
        headers = self.client_headers(client)
        capture_id = client.get("/api/app/v1/captures").json["data"]["captures"][0]["id"]
        self.assertEqual(self.run_job(client, headers, capture_id, "verify")["state"], "completed")
        # Browser-side rendering of a running rebuild; the list refresh below uses the real server.
        rebuild = {"id": "c" * 32, "kind": "rebuild_index", "state": "rebuilding", "capture_id": None,
                   "basename": "the session index", "stage": "Verifying and indexing results",
                   "results_total": 3, "results_checked": 1, "elapsed_seconds": 4.2, "message": "Rebuilding."}
        finished = {"done": False}

        def listing(route):
            response = route.fetch()
            document = response.json()
            if not finished["done"]:
                document["data"]["job"] = rebuild
            route.fulfill(response=response, json=document)

        def job(route):
            done = {**rebuild, "state": "completed", "stage": None, "message": "Session index rebuilt: 1 saved result verified, 1 indexed."}
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"schema_version": 1, "data": {"job": done if finished["done"] else rebuild}}))

        page = self.page()
        page.route("**/api/app/v1/captures", listing)
        page.route(f"**/api/app/v1/jobs/{rebuild['id']}", job)
        page.goto(self.base + "/sessions")
        expect(page.locator("#inventory-job-plate")).to_have_text("Index")
        expect(page.locator("#inventory-job-title")).to_have_text("Rebuilding the session index")
        meta = page.locator("#inventory-job-meta")
        expect(meta).to_have_text("Verifying and indexing results · 0:04 · 1 of 3 results checked")
        expect(page.get_by_role("button", name="Cancel rebuild")).to_be_visible()
        row = page.locator("#inventory-list tbody tr")
        expect(row).to_contain_text("Verified")
        expect(row).not_to_contain_text("Verifying")
        expect(page.locator("#analysed-count")).to_have_text("0 analysed sessions in the library.")
        self.screenshot(page, "sessions-rebuilding", 1440)
        # A result appears while the rebuild runs; when it finishes, the list refreshes in place.
        self.assertEqual(self.run_job(client, headers, capture_id, "analyze")["state"], "ready")
        finished["done"] = True
        expect(page.locator("#inventory-message")).to_have_text("Session index rebuilt: 1 saved result verified, 1 indexed.")
        expect(page.locator("#inventory-job")).to_be_hidden()
        expect(page.locator("#analysed-count")).to_have_text("1 analysed session in the library.")
        expect(page.locator("#analysed-results").get_by_role("link", name="Track 98")).to_be_visible()
        expect(page.locator("#analysed-results")).to_have_attribute("aria-busy", "false")
        expect(page.locator("#analysed-stale")).to_have_count(0)
        self.assert_clean(page, 1440)

    def test_list_that_cannot_refresh_says_it_may_be_out_of_date(self):
        capture_id, _ = self.analysed()
        page = self.page()
        page.goto(self.base + "/sessions")
        expect(page.locator("#inventory")).to_have_attribute("data-state", "ready")
        page.route(re.compile(r".*/sessions(\?.*)?$"), lambda route: route.fulfill(status=503, body="unavailable"))
        # Browser-side: a request answered at once with a ready analysis, as a repeated request ID would be.
        ready = {"id": "d" * 32, "kind": "analyze", "state": "ready", "capture_id": capture_id,
                 "bundle_id": "e" * 64, "message": "Analysis ready."}
        page.route("**/api/app/v1/captures/*/verify", lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps({"schema_version": 1, "data": {"job": ready}})))
        page.locator("#inventory-list .row-more > summary").click()
        page.get_by_role("button", name=re.compile("^Verify again")).click()
        expect(page.locator("#analysed-stale")).to_contain_text("This list may be out of date.")
        expect(page.locator("#analysed-stale").get_by_role("link", name="Reload this list")).to_have_attribute("href", "/sessions")
        expect(page.locator("#analysed-results")).to_have_attribute("aria-busy", "false")
        self.assert_clean(page, 1440)
