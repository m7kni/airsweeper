"""Read the real worker's archive vector count in Coverage."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from time import monotonic, sleep

from playwright.sync_api import Page, expect

from airsweeper.viewer import migrate, refresh
from airsweeper.viewer.db import Database
from tests.viewer.data import servers
from tests.viewer.data.embeddings import gateway
from tools.viewer.run import Viewer

EDITS = True


@contextmanager
def viewer_settings(folder, pg):
    # Repeated pager messages share one passage after their heading is stripped.
    pg.execute("""UPDATE radio.document SET text='12:34 Please move the vehicle',
        text_hash=left(encode(sha256(convert_to('12:34 Please move the vehicle','UTF8')),'hex'),32)::uuid
        WHERE part='message';
        UPDATE radio.embedding_control SET allowed='{}'""")
    pg.execute("""WITH models AS (
        INSERT INTO radio.embedding_model(name,dimensions) VALUES ('example model',2),('other model',3)
        RETURNING id,dimensions
    ), passage AS (
        SELECT left(encode(sha256(convert_to('Please move the vehicle','UTF8')),'hex'),32)::uuid AS text_hash
    )
    INSERT INTO radio.embedding(text_hash,model,vec)
    SELECT md5('invented archive vector '||n)::uuid,id,'[0,1]'::halfvec
    FROM generate_series(1,11050) n CROSS JOIN models WHERE dimensions=2
    UNION ALL SELECT text_hash,id,'[0,1]'::halfvec FROM passage CROSS JOIN models""")
    # The worker must not publish while the underlying passage projection is partial.
    # Prepare that projection before the server starts its real coverage timer.
    with pg.transaction():
        migrate.finish(pg, servers.READER)

    edit = pg.info.dsn
    read = servers.as_reader(edit)

    async def prepare():
        db = Database(read, edit)
        await db.open()
        try:
            assert await refresh.refresh(db, 30)
        finally:
            await db.close()

    with ThreadPoolExecutor(1) as other:  # Playwright runs its event loop on this thread.
        other.submit(lambda: asyncio.run(prepare())).result(timeout=40)
    with gateway(folder):
        yield "embedding_file='embedding.json'\n"


def _open(page: Page, viewer: Viewer) -> None:
    deadline = monotonic() + 15
    while not viewer.pg.execute(
        "SELECT 1 FROM viewer_derived.archive_total WHERE name='embedding'"
    ).fetchone():
        assert monotonic() < deadline, "The worker did not publish archive vector coverage"
        sleep(0.05)
    page.goto(viewer.url + "#/coverage")
    _counts(page)


def _counts(page: Page) -> None:
    table = page.get_by_role("table", name="Vector coverage by model")
    matched = table.get_by_role("row", name="example model", exact=False)
    expect(matched.get_by_role("cell")).to_have_text(["1", "11,050", "0"])
    incompatible = table.get_by_role("row", name="other model", exact=False)
    expect(incompatible.get_by_role("cell")).to_have_text(["0", "0", "1"])
    passages = page.get_by_role("table", name="Passage coverage")
    expect(
        passages.get_by_role("row", name="Message", exact=False).get_by_role("cell")
    ).to_have_text(["1", "1", "100%"])
    expect(page.get_by_text("not the whole index", exact=False)).to_have_count(0)
    expect(page.get_by_text("Some current passages have no compatible vector.")).to_have_count(0)


def check(page: Page, viewer: Viewer) -> None:
    _open(page, viewer)
    counted = page.get_by_text("Whole index as of", exact=False).get_by_role("time")
    as_of = counted.get_attribute("datetime")
    assert as_of is not None
    # Age the display, not the database or worker. Refresh still shows that same count.
    page.clock.set_fixed_time(datetime.fromisoformat(as_of) + timedelta(minutes=8))
    page.get_by_role("button", name="Refresh coverage").click()
    _counts(page)
    expect(counted).to_have_attribute("datetime", as_of)
    expect(page.get_by_text("8 min ago", exact=False)).to_be_visible()
    expect(page.get_by_text("may be out of date", exact=False)).to_be_visible()
    # Retained vectors alone do not warn. A selected model with waiting work does.
    waiting = page.get_by_text("Eligible passages are waiting for vectors.", exact=False)
    expect(waiting).to_have_count(0)
    page.get_by_role("checkbox", name="POCSAG", exact=True).check()
    page.get_by_role("button", name="Save and estimate").click()
    expect(waiting).to_be_visible()
    _counts(page)


def keyboard(page: Page, viewer: Viewer) -> None:
    _open(page, viewer)
    refresh = page.get_by_role("button", name="Refresh coverage")
    viewer.tab_to(page, refresh)
    with page.expect_response("**/api/v1/coverage"):
        page.keyboard.press("Enter")
    _counts(page)
    expect(refresh).to_be_focused()
