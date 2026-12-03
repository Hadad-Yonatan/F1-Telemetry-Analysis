"""Real Chromium checks of lasting analysis outcomes and an unreadable Recordings folder in Sessions."""

import os
import unittest
from pathlib import Path

from playwright.sync_api import expect

from browser_tests import test_analysis_browser as analysis_browser
from tests.test_app_inventory import write_capture
from tests.test_capture_inventory import session_packet as inventory_session_packet

# Optional: save layout screenshots for manual review (never written by default).
PROOF = os.environ.get("ANALYSIS_OUTCOME_SCREENSHOT_DIR")


class AnalysisOutcomeBrowserTests(unittest.TestCase):
    # The same isolated app, server and browser harness as the analysis browser tests.
    harness = analysis_browser.AnalysisBrowserTests
    setUpClass = classmethod(harness.setUpClass.__func__)
    setUp, stop_app, page = harness.setUp, harness.stop_app, harness.page
    row, verify, assert_clean = harness.row, harness.verify, harness.assert_clean
    del harness

    def screenshot(self, page, name):
        if PROOF:
            Path(PROOF).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(PROOF) / f"{name}-{page.viewport_size['width']}.png"), full_page=True)

    def test_no_lap_telemetry_is_a_lasting_reason_without_a_retry(self):
        write_capture(self.runtime.captures / "no-telemetry.f1cap", [inventory_session_packet(mode=18)])
        page = self.page()
        self.verify(page, "no-telemetry.f1cap")
        row = self.row(page, "no-telemetry.f1cap")
        row.get_by_role("button", name="Analyse no-telemetry.f1cap").click()
        expect(page.locator("#inventory-message")).to_contain_text("no lap telemetry", timeout=15000)
        for width, height in ((1440, 900), (390, 844)):
            with self.subTest(width=width):
                # A fresh page: the reason comes from the persisted state, not the finished job's message.
                page = self.page(width, height)
                row = self.row(page, "no-telemetry.f1cap")
                expect(row).to_contain_text("No comparable laps")
                expect(row).to_contain_text("No lap telemetry recorded")
                expect(row).not_to_contain_text("Analysis failed")
                expect(row.get_by_role("button", name="Analyse again no-telemetry.f1cap")).to_have_count(0)
                expect(row.get_by_role("button", name="Analyse no-telemetry.f1cap")).to_have_count(0)
                expect(page.locator("#inventory-message")).to_have_text("")
                self.screenshot(page, "no-lap-telemetry")
                self.assert_clean(page)

    @unittest.skipIf(os.geteuid() == 0, "permissions do not restrict root")
    def test_unreadable_recordings_folder_says_to_check_its_permissions(self):
        self.runtime.captures.chmod(0o000)
        self.addCleanup(self.runtime.captures.chmod, 0o700)
        for width, height in ((1440, 900), (390, 844)):
            with self.subTest(width=width):
                page = self.page(width, height)
                listing = page.locator("#inventory-list")
                expect(listing).to_contain_text("Couldn’t load recordings.")
                expect(listing).to_contain_text("The Recordings folder (captures/) can’t be read. "
                                                "Check this folder’s permissions")
                expect(listing).not_to_contain_text("operation storage")
                self.screenshot(page, "unreadable-recordings")
                # The failed listing is reported by the page itself, not as a script error.
                self.errors[:] = [error for error in self.errors if "503" not in error]
                self.assert_clean(page)


if __name__ == "__main__":
    unittest.main()
