"""Notice and apply a new harvest load without interrupting the viewer player."""

from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Locator, Page, expect
from psycopg import Connection

from airsweeper import listen_conversations, listen_search, listen_store
from airsweeper.harvest import bundles, leases, replica
from tests.viewer.data import AUDIO as STORED_AUDIO
from tests.viewer.data import Recording
from tests.viewer.data.servers import READER
from tests.viewer.test_edits import digest
from tests.viewer.test_harvest_load_status import sealed
from tests.viewer.test_recordings import PLAN
from tools.viewer.check_calls import keys
from tools.viewer.check_player import AUDIO, reaches, tone
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

SOUND = True
STATUS = "/api/v1/harvest/status"


def viewer_settings(_folder: Path, pg: Connection) -> str:
    # Each browser run owns a disposable copy. The real loader needs a dedicated
    # search copy, not the standalone one containing the default invented evening.
    pg.execute("ALTER SCHEMA radio RENAME TO invented_evening; CREATE SCHEMA radio")
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    pg.execute(f"GRANT USAGE ON SCHEMA radio TO {READER}")
    pg.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA radio TO {READER}")
    return ""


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
    fixture = viewer.audio.parent
    path = fixture / "player.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, STORED_AUDIO, sound.rows, sound.source)
    listen_search.sync(
        viewer.pg, path, owner=digest(sound.name), part="events", digest=bundles.sha(path)
    )
    listen_conversations.rebuild(viewer.pg, replica=True)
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
    expect(page.get_by_role("heading", name="Sweep history", level=1)).to_be_visible()
    viewer.pg.execute(f"REVOKE SELECT ON radio.harvest_job FROM {READER}")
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

    def poll() -> dict:
        with page.expect_response(lambda r: urlsplit(r.url).path == STATUS) as response:
            page.clock.fast_forward(5100)
        return response.value.json()["status"]

    viewer.pg.execute(f"GRANT SELECT ON radio.harvest_job TO {READER}")
    viewer.pg.execute("INSERT INTO radio.harvest_plan(plan) VALUES(%s)", (PLAN,))
    results = fixture / "results"

    def accepted(number: int, minutes: int) -> None:
        viewer.pg.execute(
            """INSERT INTO radio.harvest_job(plan,ordinal,cost,memory_mib,threads,seconds,state,digest,artifact)
            VALUES(%s,%s,1,1,1,%s,'done',%s,1)""",
            (PLAN, number, minutes * 60, sealed(results, number, minutes)),
        )

    def load_result(number: int) -> None:
        replica.consume(viewer.pg, {"results": results}, PLAN, None, True, ordinal=number)

    accepted(1, 30)
    accepted(2, 45)
    load_result(1)
    poll()
    expect(summary).to_contain_text("Last loaded")
    expect(summary).to_contain_text("1 recording loaded · 1 waiting to load · 0.50 hours recorded")
    before = page.evaluate(f"{AUDIO}.currentTime")

    accepted(3, 60)
    poll()
    expect(summary).to_contain_text("1 recording loaded · 2 waiting to load · 0.50 hours recorded")
    expect(changed).to_have_count(0)

    load_result(2)
    second = poll()
    expect(changed).to_be_visible()
    expect(summary).to_contain_text("1 recording loaded")
    activate(refresh)
    both = "2 recordings loaded · 1 waiting to load · 1.25 hours recorded"
    expect(summary).to_contain_text(both)
    expect(changed).to_have_count(0)
    expect(refresh).to_be_focused()

    # Stand in for the preceding load having run on an older release. The real
    # loader must top up the same accepted result and leave its first load alone.
    viewer.pg.execute(
        f"""UPDATE radio.harvest_source SET loader=1 WHERE source=(
        SELECT {replica.SOURCE} FROM radio.harvest_job j WHERE j.plan=%s AND j.ordinal=2)""",
        (PLAN,),
    )
    replica.consume(viewer.pg, {"results": fixture / "missing"}, PLAN, None, True, ordinal=2)
    assert poll() == second
    expect(changed).to_have_count(0)
    load_result(2)
    poll()
    expect(changed, "Successful top-up did not announce new harvest results").to_be_visible()
    activate(refresh)
    expect(summary).to_contain_text(both)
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
