"""The verified report opens in place for viewing (frame, Cmd-click, typed URL); downloads stay attachments."""

import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path

from f1_telemetry.bundle import verify_bundle
from f1_telemetry.library import import_bundles, init_library
from tests.test_library import write_fixture


@unittest.skipUnless(find_spec("flask"), "requires the optional library extra")
class ReportViewDispositionTests(unittest.TestCase):
    def setUp(self):
        from f1_telemetry.library_web import create_app

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        bundle = write_fixture(root, "bundle")
        self.raw = (bundle / "report.html").read_bytes()
        database = root / "index.sqlite3"
        init_library(database)
        import_bundles(database, [bundle])
        self.client = create_app(database).test_client()
        self.report = f"/artifacts/{verify_bundle(bundle).bundle_id}/report.html"

    def assert_sandboxed(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, self.raw)
        policy = response.headers["Content-Security-Policy"]
        self.assertTrue(policy.startswith("sandbox allow-scripts allow-downloads;"), policy)
        self.assertNotIn("allow-same-origin", policy)
        self.assertIn("connect-src 'none'", policy)
        self.assertIn("frame-ancestors 'self'", policy)
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["Content-Type"], "text/html; charset=utf-8")

    def test_view_requests_render_inline_in_the_sandbox(self):
        cases = {
            "frame": {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin"},
            "cmd-click or new tab from the app": {"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "same-origin"},
            "typed or bookmarked URL": {"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "none"},
            "browser without fetch metadata": {},
        }
        for name, headers in cases.items():
            with self.subTest(name):
                response = self.client.get(self.report + "?embed=1", headers=headers)
                self.assert_sandboxed(response)
                self.assertNotIn("Content-Disposition", response.headers)

    def test_downloads_and_other_requests_stay_attachments(self):
        attachment = 'attachment; filename="report.html"'
        cases = {
            "download link": ("", {"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "same-origin"}),
            "download without fetch metadata": ("", {}),
            "another site": ("?embed=1", {"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "cross-site"}),
            "a sibling site": ("?embed=1", {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-site"}),
            "not a document": ("?embed=1", {"Sec-Fetch-Dest": "object", "Sec-Fetch-Site": "same-origin"}),
            "other embed value": ("?embed=yes", {"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "same-origin"}),
        }
        for name, (query, headers) in cases.items():
            with self.subTest(name):
                response = self.client.get(self.report + query, headers=headers)
                self.assert_sandboxed(response)
                self.assertEqual(response.headers["Content-Disposition"], attachment)


if __name__ == "__main__":
    unittest.main()
