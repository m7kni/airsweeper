"""Open the actual survey export offline, on a phone and with a keyboard."""

from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from tests.test_survey_export import invented_catalogue, run_export


def main() -> None:
    with TemporaryDirectory() as scratch, sync_playwright() as playwright:
        root = Path(scratch)
        output = root / "survey.html"
        result = run_export(invented_catalogue(root / "invented.sqlite"), output)
        assert result.returncode == 0, result.stderr
        url = output.as_uri()
        with (
            playwright.chromium.launch() as browser,
            browser.new_context(
                offline=True,
                java_script_enabled=False,
                viewport={"width": 320, "height": 640},
                is_mobile=True,
                has_touch=True,
            ) as context,
        ):
            page = context.new_page()
            requests = []
            page.on("request", lambda request: requests.append(request.url))
            page.goto(url)
            main = page.get_by_role("main")
            heading = main.get_by_role("heading", name="Frequency bands")
            jump = main.get_by_role("link", name="Jump to frequency bands")
            top = main.get_by_role("link", name="Back to top")

            page.keyboard.press("Tab")
            expect(jump).to_be_focused()
            page.keyboard.press("Enter")
            expect(heading).to_be_focused()
            table = main.get_by_role("table")
            expect(table.get_by_role("columnheader")).to_have_text(["Frequency range", "Signals"])
            expect(table.get_by_role("rowheader")).to_have_text(
                ["101 to under 102 MHz", "102 to under 103 MHz"]
            )
            expect(table.get_by_role("cell")).to_have_text(["2", "1"])
            assert page.evaluate("document.documentElement.clientWidth") == 320
            assert page.evaluate("document.documentElement.scrollWidth") == 320
            page.keyboard.press("Tab")
            expect(top).to_be_focused()
            page.keyboard.press("Enter")
            expect(main.get_by_role("heading", level=1)).to_be_focused()
            assert requests == [url], "The page requested something other than the local export"
    print("Chromium: offline survey, 320 px layout, table and keyboard navigation passed")


if __name__ == "__main__":
    main()
