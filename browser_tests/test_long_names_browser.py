"""Real Chromium check for Fix 14F: long recording file names wrap instead of scrolling at 390 px."""

import os
import re
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

from f1_telemetry.app_runtime import TERMINAL, RecordingRuntime
from f1_telemetry.local_app import create_app
from tests.test_app_lap_selection import write_laps
from tests.test_app_runtime import free_port, wait_for

PROOF = os.environ.get("F1_TELEMETRY_SCREENSHOT_DIR")
# A 32-hex-digit name, as the acceptance sweep saw: wider than the 390 px list column.
NAME = "4e7bc661954648b7b0774859643c0834.f1cap"


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


class LongNameBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="f1-fix14f-browser-")
        self.addCleanup(temp.cleanup)
        self.runtime = RecordingRuntime(Path(temp.name).resolve() / "data", udp_port=free_port(), connection_timeout=2)
        self.addCleanup(self.runtime.close)
        app = create_app(self.runtime)
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        write_laps(self.runtime.captures / NAME)
        self.capture_id, self.bundle_id = self.analyse(app)
        self.errors = []

    def analyse(self, app):
        client = app.test_client()
        token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/sessions").text)[1]
        headers = {"Origin": "http://localhost", "X-CSRF-Token": token}
        capture_id = client.get("/api/app/v1/captures").json["data"]["captures"][0]["id"]
        for action in ("verify", "analyze"):
            job = client.post(f"/api/app/v1/captures/{capture_id}/{action}", headers=headers,
                              json={"request_id": uuid.uuid4().hex}).json["data"]["job"]
            final = wait_for(lambda: (state := client.get(f"/api/app/v1/jobs/{job['id']}").json["data"]["job"])
                             and state["state"] in TERMINAL and state, timeout=30)
        self.assertEqual(final["state"], "ready", final)
        return capture_id, final["bundle_id"]

    def page(self, width, height):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("console", lambda message: self.errors.append(message.text) if message.type == "error" else None)
        return page

    def test_long_file_names_do_not_scroll_horizontally_at_390(self):
        pages = (("analysis", "/analysis", "#lap-picker-list .recording-list__name"),
                 ("sessions", "/sessions", None),
                 ("laps", f"/analysis/{self.capture_id}", None),
                 ("workspace", f"/workspace/{self.bundle_id}", None))
        for width, height in ((390, 844), (1440, 900)):
            page = self.page(width, height)
            for name, path, name_locator in pages:
                with self.subTest(page=name, width=width):
                    page.goto(self.base + path)
                    page.wait_for_load_state("networkidle")
                    if name_locator:
                        expect(page.locator(name_locator)).to_have_text(NAME)
                    else:
                        self.assertIn(NAME.split(".")[0], page.locator("main").inner_text())
                    if PROOF:
                        Path(PROOF).mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(Path(PROOF) / f"fix14f-{name}-{width}.png"), full_page=True)
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
