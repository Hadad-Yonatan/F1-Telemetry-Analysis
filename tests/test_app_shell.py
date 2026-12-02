"""Shared app shell: navigation, status snapshot, placeholders and per-route policy."""

import re
from contextlib import closing
import sqlite3
import tempfile
import unittest
import uuid
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from f1_telemetry.app_runtime import AppError, RecordingRuntime
from f1_telemetry.bundle import verify_bundle
from f1_telemetry.library import import_bundles, init_library
from tests.test_app_runtime import free_port
from tests.test_library import write_fixture

APP_PAGES = {"/": "Record", "/sessions": "Sessions", "/analysis": "Analysis", "/settings": "Settings"}


def current_nav(html):
    return re.findall(r'<a href="[^"]*" aria-current="page">([^<]+)</a>', html)


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class AppShellTests(unittest.TestCase):
    def setUp(self):
        from f1_telemetry.local_app import create_app
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.runtime = RecordingRuntime(self.root / "data", udp_port=free_port())
        self.addCleanup(self.runtime.close)
        self.app = create_app(self.runtime)
        self.client = self.app.test_client()
        self.bundle = write_fixture(self.root / "fixtures", "bundle")
        self.bundle_id = verify_bundle(self.bundle).bundle_id
        import_bundles(self.runtime.library_database, [self.bundle])
        self.token = re.search(r'name="csrf-token" content="([^"]+)"', self.client.get("/").text)[1]

    def test_primary_navigation_marks_exactly_one_current_section(self):
        pages = {**APP_PAGES, "/experiments": "Settings", f"/sessions/{self.bundle_id}": "Sessions",
                 f"/sessions/{self.bundle_id}/laps/1": "Sessions", f"/reports/{self.bundle_id}": "Sessions"}
        for path, section in pages.items():
            with self.subTest(path=path):
                page = self.client.get(path)
                self.assertEqual(page.status_code, 200)
                html = page.text
                self.assertEqual(current_nav(html), [section])
                self.assertRegex(html, r'<body[^>]*>\s*<a class="skip-link" href="#main">Skip to content</a>')
                self.assertIn('<main id="main"', html)
                for label in APP_PAGES.values():
                    self.assertIn(f">{label}</a>", html)
                self.assertNotIn("Setup experiments</a></li>", html, "experiments stay out of primary navigation")
                self.assertNotIn(str(self.runtime.library_database), html.split("<main")[0])
                self.assertNotIn("Index: <code>", html)

    def test_unknown_page_has_no_current_section_and_offers_working_links(self):
        page = self.client.get("/no-such-page")
        self.assertEqual(page.status_code, 404)
        self.assertEqual(current_nav(page.text), [])
        self.assertIn("Go to Record", page.text)
        self.assertIn("Go to Sessions", page.text)
        self.assertIn("script-src 'self'", page.headers["Content-Security-Policy"])

    def test_token_exists_only_on_pages_that_host_mutations(self):
        # Record hosts recording controls; Sessions hosts inventory rename/archive/verify;
        # Settings hosts the UDP port and index rebuild.
        for path in APP_PAGES:
            html = self.client.get(path).text
            self.assertEqual(self.token in html, path in ("/", "/sessions", "/settings"), path)
            self.assertEqual('id="stop"' in html, path == "/", path)
            self.assertEqual('id="status-board"' in html, path != "/", path)
            self.assertIn("status.js", html)

    def test_route_specific_content_security_policies(self):
        from f1_telemetry.local_app import APP_CSP
        for path in (*APP_PAGES, "/experiments", f"/sessions/{self.bundle_id}", "/api/app/v1/status"):
            with self.subTest(path=path):
                policy = self.client.get(path).headers["Content-Security-Policy"]
                self.assertEqual(policy, APP_CSP)
                self.assertNotIn("unsafe-inline", policy)
                self.assertNotIn("http", policy)
        report = self.client.get(f"/reports/{self.bundle_id}").headers["Content-Security-Policy"]
        self.assertEqual(report, APP_CSP + "; frame-src 'self'")
        artifact = self.client.get(f"/artifacts/{self.bundle_id}/report.html?embed=1", headers={
            "Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin"})
        artifact_policy = artifact.headers["Content-Security-Policy"]
        self.assertTrue(artifact_policy.startswith("sandbox allow-scripts allow-downloads;"))
        self.assertIn("connect-src 'none'", artifact_policy)
        self.assertNotIn("allow-same-origin", artifact_policy)
        self.assertNotIn(self.token, artifact.text)
        api = self.client.get("/api/v1/sessions").headers["Content-Security-Policy"]
        self.assertNotIn("script-src", api)
        frame = self.client.get(f"/reports/{self.bundle_id}").text
        self.assertIn('sandbox="allow-scripts allow-downloads"', frame)

    def test_placeholders_are_truthful_and_contain_no_controls(self):
        analysis = self.client.get("/analysis").text
        # Since Task 7 results open in the telemetry workspace; the page says so and still runs nothing.
        self.assertIn("Each result opens in the telemetry workspace", analysis)
        self.assertNotIn("not available here yet", analysis)
        self.assertIn("Nothing on this page runs an analysis.", analysis)
        # Settings hosts real controls since Task 9 (tests/test_app_settings.py).
        settings = self.client.get("/settings").text
        self.assertIn(f">{self.runtime.udp_port}<", settings)
        self.assertIn(str(self.runtime.root), settings)
        self.assertIn('href="/experiments"', settings)
        for html in (analysis,):
            main = html.split('<main', 1)[1]
            for control in ("<form", "<input", "<select", "<button", "<textarea"):
                self.assertNotIn(control, main)

    def test_status_snapshot_reflects_active_recording_and_last_operation(self):
        idle = self.client.get("/sessions").text
        self.assertIn('data-state="idle"', idle)
        self.assertIn("No recording in progress", idle)
        headers = {"Origin": "http://localhost", "X-CSRF-Token": self.token}
        job = self.client.post("/api/app/v1/record", headers=headers, json={"request_id": uuid.uuid4().hex}).json["data"]["job"]
        for path in ("/sessions", "/analysis", "/settings", f"/sessions/{self.bundle_id}"):
            html = self.client.get(path).text
            self.assertIn('data-state="waiting" data-kind="record"', html, path)
            self.assertIn("Open recording", html, path)
        self.assertEqual(self.runtime.status()["id"], job["id"], "page renders never change the operation")
        self.client.post(f'/api/app/v1/jobs/{job["id"]}/stop', headers=headers, json={})
        self.runtime.close()
        html = self.client.get("/sessions").text
        self.assertIn('data-state="idle"', html)
        self.assertIn("Last: Cancelled · started", html)

    def test_status_storage_failure_renders_unknown_instead_of_idle(self):
        for error in (sqlite3.OperationalError("locked"), OSError("gone"), AppError("changed")):
            with self.subTest(error=type(error).__name__), patch.object(self.runtime, "status", side_effect=error):
                page = self.client.get("/sessions")
                self.assertEqual(page.status_code, 200)
                self.assertIn('data-state="unreachable"', page.text)
                self.assertIn("Recording status unavailable", page.text)
                self.assertNotIn("No recording in progress", page.text)

    def test_full_app_filters_collapse_until_a_filter_is_active(self):
        plain = self.client.get("/sessions").text
        self.assertIn('<details class="filters-panel">', plain)
        filtered = self.client.get("/sessions?mode=race&track_id=10").text
        self.assertIn('<details class="filters-panel" open>', filtered)
        self.assertIn("2 active", filtered)
        self.assertIn("No sessions match these filters.", filtered)
        sized = self.client.get("/sessions?page_size=5").text
        self.assertIn('<details class="filters-panel">', sized, "page size alone is not a filter")

    def test_sessions_empty_states_do_not_contradict_the_count(self):
        beyond = self.client.get("/sessions?page=99").text
        self.assertIn("1 analysed session in the library.", beyond)
        self.assertIn("No sessions on this page.", beyond)
        self.assertIn('href="/sessions"', beyond)
        self.assertNotIn("No analysed sessions", beyond)
        self.assertNotIn("match these filters", beyond)

    def test_filtered_page_past_the_end_offers_first_page_and_singular_lede(self):
        beyond = self.client.get("/sessions?mode=time-trial&page=99").text
        self.assertIn("1 analysed session in the library matches these filters.", beyond)
        self.assertIn("No sessions on this page.", beyond)
        self.assertIn('href="/sessions?mode=time-trial"', beyond)
        self.assertNotIn("No sessions match these filters", beyond)
        none = self.client.get("/sessions?mode=race").text
        self.assertIn("0 analysed sessions in the library match these filters.", none)

    def test_status_board_uses_the_single_terminal_tuple(self):
        from f1_telemetry.app_runtime import TERMINAL
        for path in APP_PAGES:
            self.assertIn(f'data-terminal="{" ".join(TERMINAL)}"', self.client.get(path).text)
        status = self.client.get("/library_assets/status.js")
        self.assertIn('hourCycle: "h23"', status.text)
        self.assertNotIn('"buffer_full", "error"', status.text)
        status.close()

    def test_record_page_renders_the_status_snapshot_before_polling(self):
        idle = self.client.get("/").text
        self.assertIn('id="record-board" data-state="idle"', idle)
        self.assertRegex(idle, r'id="record-plate">\s*Ready')
        headers = {"Origin": "http://localhost", "X-CSRF-Token": self.token}
        self.client.post("/api/app/v1/record", headers=headers, json={"request_id": uuid.uuid4().hex})
        active = self.client.get("/").text
        self.assertIn('id="record-board" data-state="waiting" data-kind="record"', active)
        self.assertRegex(active, r'id="record-plate">\s*<span class="rec-dot" aria-hidden="true"></span>Rec')
        self.assertIn('id="state" role="status" aria-live="polite">Waiting for telemetry<', active)
        with patch.object(self.runtime, "status", side_effect=sqlite3.OperationalError("locked")):
            failed = self.client.get("/").text
        self.assertIn('id="record-board" data-state="unreachable"', failed)
        self.assertRegex(failed, r'id="record-plate">\s*Unknown')

    def test_long_values_are_escaped(self):
        name = "<b>Autódromo Internacional del Circuito de Prueba Extremadamente Largo</b>" * 3
        with closing(sqlite3.connect(self.runtime.library_database)) as db, db:
            db.execute("UPDATE sessions SET track_name=?", (name,))
        for path in ("/sessions", f"/sessions/{self.bundle_id}"):
            html = self.client.get(path).text
            self.assertNotIn("<b>Autódromo", html)
            self.assertIn("&lt;b&gt;Autódromo", html)


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class StandaloneLibraryShellTests(unittest.TestCase):
    def test_standalone_empty_library_says_nothing_is_indexed(self):
        from f1_telemetry.library_web import create_app
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / "index.sqlite3"
            init_library(database)
            html = create_app(database).test_client().get("/").text
            self.assertIn("No analysed sessions yet.", html)
            self.assertNotIn("match these filters", html)

    def test_standalone_library_stays_script_free_with_expanded_filters(self):
        from f1_telemetry.library_web import create_app
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / "index.sqlite3"
            init_library(database)
            client = create_app(database).test_client()
            page = client.get("/")
            policy = page.headers["Content-Security-Policy"]
            self.assertNotIn("script-src", policy)
            self.assertNotIn("connect-src", policy)
            self.assertIn("font-src 'self'", policy)
            self.assertNotIn("<script", page.text)
            self.assertNotIn("status-board", page.text)
            self.assertIn('<details class="filters-panel" open>', page.text)
            self.assertEqual(current_nav(page.text), ["Sessions"])
            self.assertIn("Setup experiments</a>", page.text)
            self.assertIn(f"Index: <code>{database}</code>", page.text)
            for name in ("library.css", "fonts/barlow-condensed-700-latin.woff2", "fonts/AtkinsonHyperlegible-Regular.woff2",
                         "fonts/BarlowCondensed-OFL.txt", "fonts/AtkinsonHyperlegible-OFL.txt"):
                asset = client.get(f"/library_assets/{name}")
                self.assertEqual(asset.status_code, 200, name)
                asset.close()


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class FormatterTests(unittest.TestCase):
    def test_duration_and_clock(self):
        from f1_telemetry.local_app import format_clock, format_duration
        cases = {None: "0:00", 0: "0:00", 5.9: "0:05", 65: "1:05", 3599: "59:59", 3600: "1:00:00",
                 36000.4: "10:00:00", 360000: "100:00:00", -3: "0:00"}
        for value, expected in cases.items():
            self.assertEqual(format_duration(value), expected, value)
        self.assertEqual(format_clock(None), "")
        self.assertRegex(format_clock(1_700_000_000.5), r"^\d{2}:\d{2}$")


if __name__ == "__main__":
    unittest.main()
