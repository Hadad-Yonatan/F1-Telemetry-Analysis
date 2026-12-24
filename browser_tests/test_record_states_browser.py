"""Real Chromium checks of Record and the status board while busy, offline or unable to save."""

import os
import stat
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

from f1_telemetry.app_runtime import RecordingRuntime
from f1_telemetry.local_app import create_app
from tests.test_app_runtime import free_port, wait_for


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


class RecordStatesBrowserTests(unittest.TestCase):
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
        self.udp_port = free_port()
        self.server = None
        self.start_app()
        self.addCleanup(self.stop_app)
        self.context = self.browser.new_context(viewport={"width": 1440, "height": 900})
        self.addCleanup(self.context.close)
        self.errors = []
        self.page = self.context.new_page()
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))

    def start_app(self, port=0):
        self.runtime = RecordingRuntime(self.root / "data", udp_port=self.udp_port, connection_timeout=2)
        self.server = make_server("127.0.0.1", port, create_app(self.runtime), threaded=True, request_handler=QuietHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def stop_app(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
            self.runtime.close()

    def screenshot(self, page, name):
        directory = os.environ.get("F1_TELEMETRY_SCREENSHOT_DIR")
        if not directory:
            return
        Path(directory).mkdir(parents=True, exist_ok=True)
        size = page.viewport_size
        page.set_viewport_size({"width": 1440, "height": 900})
        page.screenshot(path=str(Path(directory) / f"{name}-1440.png"))
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=str(Path(directory) / f"{name}-390.png"), full_page=True)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
        page.set_viewport_size(size)

    def background(self, kind):
        """A real background operation holding the lease until cancelled."""
        started = threading.Event()

        def work(job, stop, update):
            started.set()
            stop.wait(20)
            return "cancelled", "Cancelled. Nothing from this run was saved.", None

        fields = {"state": "rebuilding" if kind == "rebuild_index" else "verifying", "stage": "Working",
                  "basename": "the session index" if kind == "rebuild_index" else "a.f1cap"}
        job = self.runtime.start_background(kind, uuid.uuid4().hex, None, fields, work)
        started.wait(2)
        self.addCleanup(lambda: self.runtime.background_status() and self.runtime.stop(job["id"]))
        return job

    def test_background_work_disables_record_and_header_says_where_to_cancel(self):
        page = self.page
        # A previous timed-out check is the "Last:" the sweep saw while busy.
        self.runtime.connection_timeout = 0.1
        probe = self.runtime.start("probe", uuid.uuid4().hex)
        wait_for(lambda: self.runtime.status(probe["id"])["state"] == "timed_out")
        cases = (("verify", "Verify", "Verifying a recording", "Cancel it in Sessions."),
                 ("analyze", "Analyse", "Analysing a recording", "Cancel it in Sessions or on its lap selection page."),
                 ("rebuild_index", "Index", "Rebuilding the session index", "Cancel it in Sessions or Settings."))
        for kind, plate, label, cancel in cases:
            with self.subTest(kind=kind):
                job = self.background(kind)
                page.goto(self.base)
                expect(page.get_by_role("status")).to_have_text(label)
                expect(page.locator("#record-plate")).to_have_text(plate)
                expect(page.locator("#message")).to_have_text(
                    f"Recording and connection checks are unavailable until it finishes. {cancel}")
                expect(page.locator("#counts")).to_be_hidden()
                expect(page.locator("#stop")).to_be_hidden()
                for name in ("Start recording", "Check connection"):
                    expect(page.get_by_role("button", name=name, exact=True)).to_be_disabled()
                if kind == "verify":
                    self.screenshot(page, "record-busy-verify")
                page.goto(self.base + "/settings")
                strip = page.get_by_role("complementary", name="Recording status")
                expect(strip).to_have_attribute("data-state", "busy")
                expect(strip.locator("#board-plate")).to_have_text(plate)
                expect(strip.locator("#board-label")).to_have_text(label)
                expect(strip.locator("#board-meta")).to_contain_text(cancel)
                expect(strip.get_by_role("link", name="Open Sessions")).to_have_attribute("href", "/sessions")
                if kind == "analyze":
                    self.screenshot(page, "header-busy-analyse")
                self.runtime.stop(job["id"])
                wait_for(lambda: self.runtime.background_status() is None)
                expect(strip.locator("#board-plate")).to_have_text("Ready")
                expect(strip.locator("#board-meta")).to_contain_text("Last: Connection timed out")
                expect(strip.get_by_role("link", name="Go to Record")).to_have_attribute("href", "/")
        page.goto(self.base)
        expect(page.get_by_role("status")).to_have_text("Connection timed out")
        expect(page.get_by_role("button", name="Start recording")).to_be_enabled()
        self.assertEqual(self.errors, [])

    def test_unknown_busy_state_falls_back_to_accurate_409(self):
        page = self.page
        def without_operation(route):
            # An older or degraded status answer: the busy fields are missing.
            response = route.fetch()
            value = response.json()
            for key in ("operation", "recovering"):
                value.get("data", {}).pop(key, None)
            route.fulfill(response=response, json=value)

        page.route("**/api/app/v1/status", without_operation)
        page.goto(self.base)
        self.background("rebuild_index")
        # The busy state cannot be read, so the server's refusal is the safety net.
        page.get_by_role("button", name="Start recording").click()
        expect(page.get_by_role("alert")).to_have_text(
            "The session index is being rebuilt. Wait for it to finish or cancel it in Sessions or Settings.")
        self.assertIsNone(self.runtime.status())
        self.assertEqual(self.errors, [])

    def test_record_shows_cant_reach_state_and_recovers(self):
        page = self.page
        self.runtime.connection_timeout = 0.1
        probe = self.runtime.start("probe", uuid.uuid4().hex)
        wait_for(lambda: self.runtime.status(probe["id"])["state"] == "timed_out")
        page.goto(self.base)
        expect(page.get_by_role("status")).to_have_text("Connection timed out")
        port = self.server.server_port
        self.stop_app()
        expect(page.get_by_role("status")).to_have_text("Can’t reach the local app", timeout=5000)
        expect(page.locator("#record-plate")).to_have_text("Offline")
        expect(page.locator("#message")).to_have_text(
            "A recording may still be running. Reopen the app to check; this page cannot confirm it stopped.")
        expect(page.locator("#counts")).to_be_hidden()
        expect(page.get_by_text("Check UDP Telemetry")).to_have_count(0)
        expect(page.get_by_role("alert")).to_contain_text("Cannot reach the local app")
        expect(page.get_by_role("button", name="Start recording")).to_be_disabled()
        self.screenshot(page, "record-offline")
        self.start_app(port)
        expect(page.get_by_role("status")).to_have_text("Connection timed out", timeout=5000)
        expect(page.locator("#record-plate")).to_have_text("Timed out")
        expect(page.locator("#counts")).to_be_visible()
        expect(page.locator("#request-error")).to_have_text("")
        expect(page.get_by_role("button", name="Start recording")).to_be_enabled()
        self.assertEqual(self.errors, [])

    def test_read_only_captures_refuse_start_with_actionable_message(self):
        if os.geteuid() == 0:  # chmod cannot deny the superuser.
            self.skipTest("Permission checks do not apply to the superuser.")
        captures = self.runtime.captures
        mode = stat.S_IMODE(captures.stat().st_mode)
        os.chmod(captures, 0o555)
        self.addCleanup(os.chmod, captures, mode)
        page = self.page
        page.goto(self.base)
        page.get_by_role("button", name="Start recording").click()
        expect(page.get_by_role("alert")).to_contain_text("the Recordings folder (captures/) can’t be written")
        expect(page.get_by_role("alert")).to_contain_text("Nothing was recorded.")
        expect(page.get_by_role("status")).to_have_text("Ready to check connection or record")
        expect(page.get_by_role("button", name="Start recording")).to_be_enabled()
        self.assertIsNone(self.runtime.status())
        self.assertEqual(list(captures.iterdir()), [])
        self.screenshot(page, "record-readonly-captures")
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
