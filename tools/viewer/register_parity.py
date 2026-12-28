"""Compare the old signal page with Sweep history using one invented licence and carrier."""

from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from airsweeper import reference, viewer, web
from airsweeper.config import Config
from airsweeper.storage import Folder
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement
from airsweeper.viewer.settings import Settings
from tests.helpers import record
from tests.test_program import finish
from tests.test_reference import HEAD
from tests.viewer.test_app import _serving
from tools.viewer.run import launch


def compare(settings: Settings, shots: Path | None) -> None:
    with TemporaryDirectory() as directory:
        folder = Folder(Path(directory))
        folder.make()
        placement = Placement(generators()["carrier"], 433_200_000, 25.0)
        record(folder.recordings, [placement], 2.0)[1].close()
        finish(folder)
        source = folder.root / "invented.csv"
        source.write_text(
            f"{HEAD}\n433200000,T,12500,25,W,E,10,11K0F3E,-,-,Example Council,Business Radio,,,,\n"
        )
        reduced = folder.root / "reference" / reference.NAME
        assert reference.build(source, reduced, date(2026, 1, 2)) == 1
        # Both readers get only the invented register, including the viewer's bundled-copy path.
        with (
            patch.object(
                reference, "_bundled", return_value=reference.Register(reduced.read_bytes())
            ),
            _serving(web.create_app(folder, Config(country="uk"))) as old,
            _serving(viewer.create_app(settings)) as new,
            sync_playwright() as playwright,
            launch(playwright.chromium) as browser,
        ):
            for theme in ("light", "dark"):
                page = browser.new_page(color_scheme=theme)
                old_url = f"http://127.0.0.1:{old}/"
                signals = page.request.get(old_url + "api/signals").json()["signals"]
                carrier = next(s for s in signals if s["type"] and s["type"]["id"] == "carrier")
                key = carrier["id"]
                detail = old_url + f"api/signals/{key}"
                with page.expect_response(
                    lambda reply, url=detail: reply.url.partition("?")[0] == url
                ) as before:
                    page.goto(old_url + f"#/signal/{key}")
                signal = before.value.json()
                group = page.get_by_role("heading", name="Who might this be?").locator("..")
                row = group.get_by_role("row").last
                expect(row).to_contain_text("Example Council")
                organisation, licence, frequency, _ = row.get_by_role("cell").all_text_contents()
                notice = group.get_by_text(
                    "Contains information from the Ofcom Wireless Telegraphy Register"
                )
                expect(notice).to_be_visible()
                text = notice.inner_text()
                assert "© Ofcom" in text and "Open Government Licence v3.0" in text
                if shots:
                    group.screenshot(path=shots / f"register-old-{theme}.png")
                page.goto(f"http://127.0.0.1:{new}/#/sweep")
                page.get_by_label("Exact frequency in MHz").fill(str(signal["centre_hz"] / 1e6))
                page.get_by_role("button", name="Look up").click()
                with page.expect_response("**/api/v1/register?*") as after:
                    page.get_by_role("button", name="Check Ofcom register").click()
                answer = after.value.json()
                assert answer["dated"] == signal["register_date"]
                assert answer["possible_users"] == signal["possible_users"]
                table = page.get_by_role("table", name="Possible users")
                expect(table).to_contain_text(organisation)
                name, product, mhz = table.get_by_role("cell").all_text_contents()
                assert (name, product, float(mhz.removesuffix(" MHz"))) == (
                    organisation,
                    licence,
                    float(frequency),
                )
                credit = page.get_by_text(text, exact=True)
                expect(credit).to_be_visible(timeout=3000)
                assert answer["attribution"] == text
                if shots:
                    credit.scroll_into_view_if_needed()
                    page.screenshot(path=shots / f"register-viewer-{theme}.png")
                page.close()
                print(f"{theme}: register answers, date and licence match the old page")
