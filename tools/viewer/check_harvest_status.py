"""Notice and apply a new harvest load without interrupting the viewer player."""

from datetime import UTC, datetime
from urllib.parse import urlsplit

from playwright.sync_api import Locator, Page, expect

from airsweeper.harvest import leases
from tests.viewer.data import Recording
from tests.viewer.data.servers import READER
from tools.viewer.check_calls import keys, load
from tools.viewer.check_player import AUDIO, reaches, tone
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

SOUND = True
STATUS = "/api/v1/harvest/status"


def exercise(page: Page, viewer: Viewer, *, keys_only: bool) -> None:
    def activate(target: Locator) -> None:
        if keys_only:
            viewer.tab_to(page, target)
            page.keyboard.press("Enter")
        else:
            target.click()

    assert viewer.audio
    sound = Recording("load-player", "EX-Radio", datetime(2025, 1, 1, tzinfo=UTC), 154_000_000)
    sound.add("calls", "nfm", 10, seconds=45, status="audio", file="ex-load-status.mp3")
    load(viewer, sound)
    key = keys(viewer)["ex-load-status.mp3"]
    tone(viewer.audio / "ex-load-status.mp3", 45)
    prepare(viewer)
    page.clock.install()
    visit(page, viewer, f"#/calls?freq=154000000&item={key}")
    play = page.get_by_role("button", name="Play call", exact=True)
    expect(play).to_be_visible()
    activate(play)
    reaches(page, 0.2)
    page.evaluate(f"""() => {{ window.sound = {AUDIO}; window.interruptions = [];
        for (const type of ['pause', 'emptied', 'seeking']) {{
          window.sound.addEventListener(type, () => window.interruptions.push(type));
        }} }}""")

    link = page.get_by_role("navigation", name="Main").get_by_role("link", name="Sweep history")
    activate(link)
    open_detectors = page.get_by_role("button", name="Detectors", exact=True)
    activate(open_detectors)
    box = page.get_by_role("dialog", name="Detectors")
    expect(box.get_by_text("Harvest load status unavailable.")).to_be_visible()
    expect(box.get_by_role("heading", name="Harvest results in the search copy")).to_be_visible()
    summary = box.get_by_role("status").filter(has_text="hours recorded")
    changed = box.get_by_role("status").filter(has_text="New harvest results are available")
    refresh = box.get_by_role("button", name="Refresh load status")
    requests: list[str] = []
    page.on("request", lambda req: requests.append(urlsplit(req.url).path))

    def poll() -> None:
        with page.expect_response(lambda r: urlsplit(r.url).path == STATUS):
            page.clock.fast_forward(5100)

    # The browser template is a standalone copy, so stand in for the loader's
    # ledger commits here. The API test exercises the real shared harvest loader.
    viewer.pg.execute(leases.SCHEMA, prepare=False)
    viewer.pg.execute(f"GRANT SELECT ON radio.harvest_job TO {READER}")
    viewer.pg.execute("INSERT INTO radio.harvest_plan(plan) VALUES('invented')")

    def accepted(number: int, seconds: int, loaded: str | None = None) -> None:
        viewer.pg.execute(
            """INSERT INTO radio.harvest_job(plan,ordinal,cost,memory_mib,threads,seconds,state,digest,loaded)
            VALUES('invented',%s,1,1,1,%s,'done','invented',%s)""",
            (number, seconds, loaded),
        )

    accepted(1, 1800, "2025-01-01T00:00:01Z")
    accepted(2, 2700)
    poll()
    expect(summary).to_contain_text("00:00:01")
    expect(summary).to_contain_text("1 recording loaded · 1 waiting to load · 0.50 hours recorded")
    before = page.evaluate(f"{AUDIO}.currentTime")

    accepted(3, 3600)
    poll()
    expect(summary).to_contain_text("1 recording loaded · 2 waiting to load · 0.50 hours recorded")
    expect(changed).to_have_count(0)

    viewer.pg.execute("UPDATE radio.harvest_job SET loaded='2025-01-01T00:00:02Z' WHERE ordinal=2")
    poll()
    expect(changed).to_be_visible()
    expect(summary).to_contain_text("00:00:01")
    activate(refresh)
    expect(summary).to_contain_text("2 recordings loaded · 1 waiting to load · 1.25 hours recorded")
    expect(changed).to_have_count(0)
    expect(refresh).to_be_focused()

    # Loading a replacement changes the time but not the count or radio hours.
    viewer.pg.execute("UPDATE radio.harvest_job SET loaded='2025-01-01T00:00:03Z' WHERE ordinal=2")
    poll()
    expect(changed).to_be_visible()
    expect(summary).to_contain_text("00:00:02")
    activate(refresh)
    expect(summary).to_contain_text("00:00:03")
    expect(changed).to_have_count(0)
    reaches(page, before + 0.2)
    assert page.evaluate(f"{AUDIO} === window.sound && !window.sound.paused")
    assert page.evaluate("window.interruptions") == []

    page.keyboard.press("Escape")
    expect(box).to_have_count(0)
    expect(open_detectors).to_be_focused()
    reads = requests.count(STATUS)
    page.clock.fast_forward(15_000)
    assert requests.count(STATUS) == reads


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys_only=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys_only=True)
