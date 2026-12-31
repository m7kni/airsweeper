"""Exercise the installed demo, its HTTP downloads and the temporary database's lifetime."""

from __future__ import annotations

import argparse
import hashlib
import signal
import socket
import subprocess
import tempfile
from contextlib import closing, suppress
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from airsweeper.config import Viewer
from airsweeper.harvest import leases
from airsweeper.viewer import migrate, settings
from airsweeper.viewer.demo import _accounts, database
from tests.live.programs import Bench
from tests.live.simulated import VOICE_HZ
from tests.viewer.data import servers
from tests.viewer.data.servers import _ready, docker
from tools.viewer.check_player import until
from tools.viewer.dev_smoke import removed, volumes
from tools.viewer.register_parity import compare
from tools.viewer.run import launch


def exercise(url: str, shots: Path | None) -> None:
    with sync_playwright() as playwright, launch(playwright.chromium) as browser:
        for theme in ("light", "dark"):
            page = browser.new_page(color_scheme=theme)
            page.goto(url + "#/sweep")
            expect(page.get_by_role("img", name="Strongest level", exact=False)).to_be_visible()
            until(page, "() => document.querySelectorAll('table tbody tr').length > 0")
            expect(page.get_by_role("table", name="Signals found")).to_be_visible()
            if shots:
                page.screenshot(path=shots / f"sweep-{theme}.png")
            page.get_by_role("button", name="Detectors").click()
            detectors = page.get_by_role("table", name="Detector status")
            expect(detectors).to_contain_text("Bare carrier")
            expect(page.get_by_role("dialog")).to_contain_text("harvest", ignore_case=True)
            if shots:
                page.screenshot(path=shots / f"detectors-{theme}.png")
            page.get_by_label("Find a signal or detector").fill("Bare carrier")
            expect(detectors.get_by_role("row")).to_have_count(2)
            page.get_by_role("button", name="Close", exact=True).click()
            expect(page.get_by_role("dialog")).not_to_be_visible()
            # Use only invented register entries. The API test exercises the local reader.
            page.route(
                "**/api/v1/register?*",
                lambda route: route.fulfill(
                    json={
                        "dated": "2026-01-02",
                        "attribution": "Contains information from the Ofcom Wireless Telegraphy Register, © Ofcom, licensed under the Open Government Licence v3.0.",
                        "possible_users": [
                            {
                                "name": "Example Council",
                                "licence": "Business Radio",
                                "hz": 453_000_000,
                                "km": None,
                                "fits": False,
                            }
                        ],
                    }
                ),
            )
            page.get_by_label("Exact frequency in MHz").fill("453")
            page.get_by_role("button", name="Look up").click()
            page.get_by_role("button", name="Check Ofcom register").click()
            matches = page.get_by_role("table", name="Possible users")
            expect(matches).to_contain_text("Example Council")
            matches.scroll_into_view_if_needed()
            if shots:
                page.screenshot(path=shots / f"register-{theme}.png")
            api = url + "api/v1/"
            rows = page.request.get(api + "recordings").json()["recordings"]
            recording = rows[0]
            assert recording["receiver"] == "synthetic"
            uid = recording["recording"]
            page.goto(url + f"#/recordings?recording={uid}")
            page.get_by_role("link", name="See its spectrum").click()
            expect(page.get_by_role("region", name="Signal picture")).to_be_visible()
            with page.expect_download() as download:
                page.get_by_role("button", name="Download visible range (SigMF tar)").click()
            saved = download.value
            assert saved.suggested_filename == "cut.tar" and saved.path().stat().st_size > 0
            root = api + f"recordings/{uid}/"
            assert page.request.get(root + "spectrum").json()["source"] == "stored"
            params = {"frequency": recording["centre_hz"], "first": 1024, "samples": 4096}
            cut = page.request.get(root + "clip.sigmf-data", params=params)
            assert cut.ok, cut.text()
            meta = page.request.get(root + "clip.sigmf-meta", params=params).json()
            assert meta["global"]["core:sha512"] == hashlib.sha512(cut.body()).hexdigest()
            page.close()
            print(
                f"{theme}: sweep, signals, detectors, register, recording spectrum and SigMF passed"
            )


def live_processing(dsn: str, shots: Path | None) -> None:
    """The browser, radio process and loader share no Python state."""
    with tempfile.TemporaryDirectory() as directory, servers.connect(dsn) as pg:
        folder = Path(directory)
        pg.execute(leases.SCHEMA, prepare=False)
        _accounts(pg, dsn, folder)
        viewer = settings.resolve(
            Viewer(read_dsn_file="demo_read", edit_dsn_file="demo_edit"), folder
        )
        migrate.migrate(viewer)
        compare(viewer, shots)
        loader = folder / "loader.dsn"
        loader.touch(mode=0o600)
        loader.write_text(dsn)
        bench = Bench(folder, env={"AIRSWEEPER_LIVE_DSN_FILE": str(loader)})
        try:
            service = bench.start()
            live = f"live='http://127.0.0.1:{bench.port}'\n"
            with (
                servers.viewer(folder, viewer.read_dsn, live, edit=viewer.edit_dsn) as url,
                sync_playwright() as playwright,
                launch(playwright.chromium) as browser,
            ):
                for theme in ("light", "dark"):
                    page = browser.new_page(color_scheme=theme)
                    page.goto(url + "#/live")
                    page.get_by_label("Frequency (MHz)").fill(str(VOICE_HZ / 1e6))
                    page.get_by_role("button", name="Tune", exact=True).click()
                    page.get_by_label("Seconds", exact=True).fill("3")
                    page.get_by_role("button", name="Record a", exact=True).click()
                    strip = page.get_by_role("region", name="Live recordings")
                    strip.get_by_role("link", name="Processing").first.click()
                    saved = page.get_by_role("link", name="See items from recording 1")
                    expect(saved).to_be_visible(timeout=30000)
                    expect(page.get_by_text("Part 1: done")).to_be_visible()
                    if shots:
                        page.screenshot(path=shots / f"processing-{theme}.png")
                    saved.click()
                    until(
                        page, "() => !!document.querySelector('#view .rows [data-key]')", timeout=30
                    )
                    assert "recording=" in page.url
                    print(f"{theme}: live recording reached saved search items")
                    page.close()
            service.terminate()
            service.wait(timeout=15)
        finally:
            bench.end()


def cli_demo(stop: signal.Signals, shots: Path | None) -> None:
    with closing(socket.create_server(("127.0.0.1", 0))) as free:
        port = free.getsockname()[1]
    url = f"http://127.0.0.1:{port}/"
    with tempfile.TemporaryDirectory() as directory, Path(directory, "output").open("w+") as log:
        command = [
            "airsweeper",
            "demo",
            "--data",
            directory,
            "--port",
            str(port),
            "--seconds",
            "2",
        ]
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        failed = False
        try:
            for _ in range(360):
                if process.poll() is not None:
                    break
                if "the viewer is at" in Path(log.name).read_text():
                    break
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=1)
            _ready(url, process)
            log.seek(0)
            name = next(line.split()[-1] for line in log if line.startswith("Demo database: "))
            container = docker("inspect", "--format", "{{.Id}}", name)
            owned = volumes(container)
            if stop == signal.SIGINT:
                exercise(url, shots)
        except BaseException:
            failed = True
            raise
        finally:
            if process.poll() is None:
                process.send_signal(stop)
            result = process.wait(timeout=90)
            log.seek(0)
            if failed or result:
                print(log.read()[-1400:])
        assert result == 0, f"demo did not stop cleanly on {stop.name}: {result}"
        removed(container, owned)
        print(f"Demo exited cleanly on {stop.name}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shots", type=Path)
    args = parser.parse_args()
    with database() as (normal, dsn):
        owned = volumes(normal)
        live_processing(dsn, args.shots)
    removed(normal, owned)
    cli_demo(signal.SIGINT, args.shots)
    cli_demo(signal.SIGTERM, None)


if __name__ == "__main__":
    main()
