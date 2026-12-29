"""Drive the developer viewer in a browser and check the disposable database."""

from __future__ import annotations

import json

from tests.viewer.data.servers import docker


def volumes(container: str) -> set[str]:
    [info] = json.loads(docker("inspect", container))
    [port] = info["NetworkSettings"]["Ports"]["5432/tcp"]
    assert port["HostIp"] == "127.0.0.1", "the database must listen on loopback only"
    return {mount["Name"] for mount in info["Mounts"] if mount["Type"] == "volume"}


def removed(container: str, owned: set[str]) -> None:
    left = docker("ps", "--all", "--quiet", "--filter", f"id={container}")
    assert not left, "the developer database container was left behind"
    assert owned.isdisjoint(docker("volume", "ls", "--quiet").splitlines()), (
        "a developer database volume was left behind"
    )
    print("Developer database container and volumes removed.", flush=True)


def exercise(port: int, radio: str) -> None:
    from playwright.sync_api import expect, sync_playwright

    from tools.viewer.check_player import until
    from tools.viewer.check_search import rows
    from tools.viewer.run import launch

    url = f"http://127.0.0.1:{port}/"
    with sync_playwright() as playwright, launch(playwright.chromium) as browser:
        page = browser.new_page()
        page.set_default_timeout(10_000)
        page.goto(url)
        live = page.get_by_role("link", name="Live radio")
        expect(live).to_be_visible()  # the app has taken over from the static page
        health = page.request.get(url + "api/v1/health").json()
        assert health["files"]["copies"]["state"] == "available"
        saved = page.get_by_role("combobox", name="Search everything")
        saved.fill("ty")
        until(
            page,
            "document.querySelector('#topq').list.querySelector('option[value=\"type:\"]') !== null",
        )
        saved.fill("type:pocsag")
        saved.press("Enter")
        expect(rows(page).first).to_contain_text("POCSAG pager")

        live.click()
        status = page.request.get(url + "api/v1/live").json()
        assert status["available"]
        assert [(row["radio"], row["driver"]) for row in status["radios"]] == [(radio, "synthetic")]
        page.get_by_label("Frequency (MHz)").fill("144.05")
        page.get_by_role("combobox", name="Mode", exact=True).select_option("usb")
        with page.expect_response(url + f"api/v1/live/radios/{radio}/tune") as tuned:
            page.get_by_role("button", name="Tune", exact=True).click()
        assert tuned.value.ok, tuned.value.json()
        # The plot is only shown after a spectrum event from the real live service.
        try:
            until(
                page,
                "() => document.querySelector('canvas[aria-label=\"Live spectrum and waterfall\"]')"
                "?.closest('figure').hidden === false",
                timeout=30,
            )
        except AssertionError as error:
            error.add_note(str(page.request.get(url + "api/v1/live").json()["radios"]))
            raise
    print("Browser found the invented evening and plotted a tuned synthetic radio.", flush=True)
