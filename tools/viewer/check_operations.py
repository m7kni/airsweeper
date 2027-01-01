"""Switch a running synthetic stream through the real Operations tab."""

import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast

import psycopg
from playwright.sync_api import Page, Request, expect
from psycopg.types.json import Jsonb

from airsweeper import duo_control, listen_search
from airsweeper.control_agent import SyntheticAgent
from airsweeper.harvest import leases
from airsweeper.synth.paging import TEXT
from tests.viewer.data import servers
from tests.viewer.test_edits import World
from tests.viewer.test_media_catalogue import CENTRE, digest
from tests.viewer.test_redecode import Bench, generated, page_item, paging_spec
from tools.viewer.check_player import show, until, watch
from tools.viewer.run import Viewer, _run

EDITS = True


def viewer_settings(_folder: Path, pg: psycopg.Connection) -> str:
    pg.execute("CREATE SCHEMA control")
    listen_search.initialise(pg)
    pg.execute(
        "GRANT USAGE ON SCHEMA control TO viewer_read; GRANT SELECT ON control.migration,control.agent TO viewer_read"
    )
    pg.execute(leases.SCHEMA, prepare=False)
    pg.execute("""GRANT SELECT ON radio.harvest_control, radio.harvest_job TO viewer_read;
        INSERT INTO radio.harvest_plan(plan) VALUES('example');
        INSERT INTO radio.harvest_job(plan,ordinal,cost,memory_mib,threads,state)
        VALUES('example',1,1,1,1,'ready')""")
    folder = _folder / "spool"
    folder.mkdir(mode=0o700, exist_ok=True)
    (_folder / "sets").mkdir(exist_ok=True)
    return (
        f"[viewer.roots.audio]\nprefix='{folder}'\nfolder='{folder}'\n"
        "[viewer.roots.clips]\nprefix='/invented/sets'\nfolder='sets'\n"
    )


def _retry(page: Page, viewer: Viewer) -> None:
    """Retry a failed job against a generated clip, all the way to a new answer."""
    assert viewer.copies
    pg = viewer.pg
    settings = SimpleNamespace(read_dsn=pg.info.dsn, edit_dsn=pg.info.dsn)
    world = cast(World, SimpleNamespace(pg=pg, folder=viewer.copies, settings=settings))
    bench = Bench(world, viewer.copies.parent / "sets")
    bench.load(page_item(20), alone=True)
    if not bench.place().exists():  # the themes share the same immutable clip
        bench.write([generated()], info={"recording_uid": digest("recording 1")})
    with ThreadPoolExecutor(1) as other:
        assert other.submit(bench.read).result(60)
    key = bench.keys[f"{CENTRE} 20"]
    rec = bench.recording()
    path = f"{viewer.url}api/v1/redecode/{rec.hex}/{key}"
    history = page.request.get(path).json()
    [clip] = history["clips"]
    spec = paging_spec("pocsag", 2) | history["formats"][clip]
    spec.update(recording=rec.hex, key=key, clip=clip)
    [(job,)] = pg.execute(
        """INSERT INTO viewer.job(kind,spec,state,progress,total,tries)
           VALUES ('clip_decode',%s,'failed',2,3,5) RETURNING id""",
        (Jsonb(spec),),
    ).fetchall()
    pg.execute(
        "INSERT INTO viewer.clip_run(job,recording,item_key,answer) VALUES(%s,%s,%s,'{}')",
        (job, rec, key),
    )
    page.get_by_role("button", name="Refresh queues").click()
    retry = page.get_by_role("button", name=f"Retry clip reading {job.hex[:8]}")
    expect(retry).to_be_visible()
    if shots := os.getenv("OPERATIONS_SHOTS"):
        page.screenshot(path=Path(shots) / f"retry-{viewer.theme}.png", full_page=True)
    viewer.tab_to(page, retry)
    page.keyboard.press("Enter")
    expect(retry).to_be_hidden()
    paused_here = page.get_by_role("button", name=f"Pause clip reading {job.hex[:8]}")
    neighbour = page.get_by_role("button", name="Pause job")
    expect(page.locator(":focus").and_(paused_here.or_(neighbour))).to_be_visible()
    until(
        page, "async path => (await (await fetch(path)).json()).runs[0].state === 'done'", 20, path
    )
    [run] = page.request.get(path).json()["runs"]
    assert run["id"] == str(job) and run["input"] == spec
    assert run["answer"]["text"] == TEXT
    page.get_by_role("button", name="Refresh queues").click()
    expect(page.get_by_text("1 done", exact=False)).to_be_visible()
    print("Retried the failed clip and read the generated page with the original job inputs")


@contextmanager
def _agent(folder: Path, spool: Path) -> Iterator[subprocess.Popen]:
    agent = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "airsweeper.cli",
            "agent",
            "--synthetic",
            "--data",
            str(folder),
            "--control-dsn-file",
            str(folder / "edit.dsn"),
            "--slot",
            "1",
            "--spool",
            str(spool),
        ],
        stdin=subprocess.DEVNULL,
        env={k: v for k, v in os.environ.items() if not k.startswith("AIRSWEEPER_")},
    )
    try:
        yield agent
    finally:
        agent.terminate()
        try:
            agent.wait(timeout=5)
        except subprocess.TimeoutExpired:
            agent.kill()
            agent.wait(timeout=5)


def check(page: Page, viewer: Viewer) -> None:
    viewer.pg.execute("INSERT INTO viewer.job(kind,spec) VALUES ('example','{}')")
    assert viewer.copies
    folder = viewer.copies.parent
    viewer.pg.execute("LISTEN airsweeper_pinned")
    spool = folder / "spool" / viewer.theme
    with _agent(folder, spool) as agent:
        page.goto(viewer.url + "#/recordings")
        until(
            page,
            """async () => {
          const {radios} = await (await fetch('/api/v1/operations/radios')).json();
          return radios.some(r => r.current && r.mode === 'roving' && r.generation === 1);
        }""",
        )
        page.get_by_role("link", name="Operations").click()
        started = time.monotonic()
        page.get_by_role("button", name="Pin channel").click()
        expect(page.get_by_role("button", name="Resume sweep")).to_be_visible()
        assert next(viewer.pg.notifies(timeout=8, stop_after=1)).channel == "airsweeper_pinned"
        page.get_by_role("button", name="Refresh radios").click()
        until(page, "document.body.innerText.includes('Pinned monitoring · Last tuned to 100 MHz')")
        hits = page.request.get(viewer.url + "api/v1/search?kind=call&limit=1").json()["items"]
        [hit] = hits
        assert viewer.pg.execute(
            "SELECT freq_hz FROM radio.event WHERE event_key=%s", (hit["key"],)
        ).fetchone() == (100_000_000,)
        show(page, viewer, hit["key"])
        watch(page)
        page.get_by_role("button", name="Play call", exact=True).first.click()
        until(page, "key => window.starts.some(([id]) => id === key)", arg=hit["key"])
        elapsed = time.monotonic() - started
        print(f"Pin request to viewer playback: {elapsed:.3f} s")
        assert elapsed < 10
        page.goto(viewer.url + "#/recordings?tab=operations")
        page.get_by_role("button", name="Resume sweep").click()
        expect(page.get_by_role("button", name="Pin channel")).to_be_visible()
        until(
            page,
            """async () => {
          const {radios} = await (await fetch('/api/v1/operations/radios')).json();
          return radios.some(r => r.current && r.mode === 'roving' && r.generation === 1 && r.centre_hz > 100000000);
        }""",
        )
        assert agent.poll() is None
        page.get_by_role("button", name="Refresh radios").click()
        until(page, "document.body.innerText.includes('Roving sweep · Last tuned to')")
        for queue in ("Viewer", "Harvest", "Transcription", "Embeddings"):
            expect(page.get_by_text(queue, exact=True).first).to_be_visible()
        expect(page.get_by_text("1 ready", exact=True)).to_be_visible()
        pause = page.get_by_role("button", name="Pause job")
        pause.click()
        expect(page.get_by_text("1 paused", exact=True)).to_be_visible()
        page.get_by_role("button", name="Resume job").click()
        expect(pause).to_be_visible()
        state, spec = viewer.pg.execute(
            "SELECT state,spec FROM viewer.job WHERE kind='example'"
        ).fetchone()
        assert spec.pop("_control").isdigit()
        assert (state, spec) == ("waiting", {})
        # Stop the agent after sealing another call but before it can publish it.
        with viewer.pg.transaction():
            viewer.pg.execute("LOCK TABLE radio.event IN SHARE MODE")
            page.get_by_role("button", name="Pin channel").click()
            until(
                page,
                """async () => {
                const {radios} = await (await fetch('/api/v1/operations/radios')).json();
                return radios.some(r => r.current && r.mode === 'pinned');
            }""",
            )
            agent.terminate()
            agent.wait(timeout=5)
            with closing(sqlite3.connect(spool / "outbox.sqlite")) as db:
                [(pending,)] = db.execute("SELECT name FROM pending").fetchall()
    # Request roving before restart so a fresh capture cannot stand in for the lost one.
    page.get_by_role("button", name="Resume sweep").click()
    expect(page.get_by_role("button", name="Pin channel")).to_be_visible()
    with _agent(folder, spool):
        # The next tuning follows the first transfer, not just its acknowledgement.
        until(
            page,
            """async () => {
            const {radios} = await (await fetch('/api/v1/operations/radios')).json();
            return radios.some(r => r.current && r.mode === 'roving' && r.generation === 2 && r.centre_hz > 100000000);
        }""",
        )
        with closing(sqlite3.connect(spool / "outbox.sqlite")) as db:
            assert not db.execute("SELECT name FROM pending").fetchall()
        [latest] = page.request.get(viewer.url + "api/v1/search?kind=call&limit=1").json()["items"]
        assert latest["key"] != hit["key"]
        audio = page.request.get(f"{viewer.url}api/v1/items/{latest['key']}/audio")
        assert audio.ok and audio.body() == next((spool / pending).glob("*.mp3")).read_bytes()
        print("Restarted the synthetic agent and retrieved the interrupted call intact")
        page.get_by_role("button", name="Refresh radios").click()
        _retry(page, viewer)


def _keyboard_duo(page: Page, viewer: Viewer, folder: Path) -> None:
    page.goto(viewer.url + "#/recordings?tab=operations")
    first = page.get_by_role("button", name="Sweep on tuner 1 only")
    second = page.get_by_role("button", name="Sweep on tuner 2 only")
    expect(first).to_be_visible()
    viewer.tab_to(page, first)
    page.keyboard.press("Enter")
    expect(first).to_be_hidden()
    expect(second).to_be_focused()

    # Hold the fleet GET until the recorder starts its final visit. The real
    # tuner POST uses the assignment file and can complete despite the DB lock.
    with viewer.pg.transaction():
        viewer.pg.execute("LOCK TABLE control.agent IN ACCESS EXCLUSIVE MODE")
        with page.expect_response(viewer.url + "api/v1/operations/duo") as changed:
            page.keyboard.press("Enter")
        assert changed.value.ok
        assert duo_control.start_visit(folder, last=True) == "second"
    expect(page.get_by_text("Final visit. No more changes.")).to_be_visible()
    expect(page.get_by_role("button", name="Refresh radios")).to_be_focused()


def _duo_keyboard_check(page: Page, viewer: Viewer) -> None:
    browser = page.context.browser
    assert browser is not None
    dsn = viewer.pg.info.dsn
    with TemporaryDirectory() as scratch:
        folder = Path(scratch)
        with (
            duo_control.session(folder, fixed=False, last=False),
            servers.viewer(
                folder,
                servers.as_reader(dsn),
                edit=dsn,
                env={"AIRSWEEPER_DUO_CONTROL": str(folder)},
            ) as url,
        ):
            _run(
                lambda tab, own: _keyboard_duo(tab, own, folder),
                "keyboard",
                browser,
                Viewer(url, viewer.theme, viewer.pg),
                None,
            )


def keyboard(page: Page, viewer: Viewer) -> None:
    pg = viewer.pg
    offline = SyntheticAgent(pg, 1)
    offline.session.stop()
    pg.execute("UPDATE control.agent SET received=clock_timestamp()-interval '1 hour' WHERE slot=1")
    agent = SyntheticAgent(pg, 2)
    try:
        [(job,)] = pg.execute(
            "INSERT INTO viewer.job(kind,spec) VALUES ('example','{}') RETURNING id"
        ).fetchall()
        agent.step(pg)
        page.goto(viewer.url + "#/recordings?tab=operations")
        offline_pin = page.get_by_role("button", name="Pin channel").first
        pin = page.get_by_role("button", name="Pin channel").last
        resume = page.get_by_role("button", name="Resume sweep")
        expect(pin).to_be_visible()
        expect(offline_pin).to_have_attribute("disabled", "")
        refresh = page.get_by_role("button", name="Refresh radios")
        viewer.tab_to(page, refresh)
        page.keyboard.press("Tab")
        expect(pin).to_be_focused()
        page.keyboard.press("Enter")
        expect(resume).to_be_visible()
        expect(resume, "Operations lost focus after pinning the radio").to_be_focused()
        assert agent.step(pg).config.centre_hz == 100_000_000
        page.keyboard.press("Enter")
        expect(resume).to_be_hidden()
        expect(pin).to_be_focused()

        job_url = f"{viewer.url}api/v1/operations/jobs/{job}"
        pause_job = page.get_by_role("button", name="Pause job")
        resume_job = page.get_by_role("button", name="Resume job")
        viewer.tab_to(page, pause_job)
        page.keyboard.press("Enter")
        expect(resume_job).to_be_focused()
        page.keyboard.press("Enter")
        expect(pause_job).to_be_focused()

        posts: list[Request] = []

        def count_post(request: Request) -> None:
            if request.url == job_url and request.method == "POST":
                posts.append(request)

        page.on("request", count_post)
        # Keep the real POST pending while the operator presses Enter again and
        # moves on. The API cannot update the job until this transaction ends.
        with pg.transaction():
            pg.execute("SELECT id FROM viewer.job WHERE id=%s FOR UPDATE", (job,))
            with page.expect_request(job_url):
                page.keyboard.press("Enter")
            expect(pause_job).to_be_focused()
            page.keyboard.press("Enter")
            page.keyboard.press("Shift+Tab")
            expect(page.get_by_role("region", name="Recent background jobs")).to_be_focused()
            page.keyboard.press("Shift+Tab")
            queues = page.get_by_role("button", name="Refresh queues")
            expect(queues).to_be_focused()
        expect(resume_job).to_be_visible()
        expect(queues).to_be_focused()
        assert len(posts) == 1
    finally:
        agent.session.stop()
    _duo_keyboard_check(page, viewer)
