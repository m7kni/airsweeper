"""Follow the Processing page's two requests after recording an invented FM tone."""

from dataclasses import replace

import pytest

from tests.live.programs import Bench
from tests.live.simulated import VOICE_HZ
from tests.live.waiting import until
from tests.viewer.test_edits import World, world
from tests.viewer.test_live import bench

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["bench", "world"]


@pytest.mark.parametrize("mode", ["nfm", "cw", "wfm"])
def test_live_processing_reaches_saved_items(
    bench: Bench, world: World, postgres, mode: str
) -> None:
    _, dsn = postgres
    bench.env["AIRSWEEPER_LIVE_DSN_FILE"] = str(dsn)
    bench.start()
    world.settings = replace(world.settings, live=f"http://127.0.0.1:{bench.port}")
    page = world.browser()
    base = "/api/v1/live"
    radio = f"{base}/radios/a"
    order = {"hz": VOICE_HZ, "mode": mode}
    if mode != "nfm":
        order["slot"] = 0
    assert page.post(f"{radio}/tune", json=order).is_success
    name = page.post(f"{radio}/record", json={"seconds": 3}).json()["recording"]["id"]
    assert bench.ended(name)["state"] == "complete"
    url = f"{base}/recordings/{name}"
    (uid,) = until(
        lambda: page.get(f"{url}/saved").json()["recordings"], what="the saved live recording"
    )
    until(
        lambda: (
            page.get(url).json()["recording"]["processing"] == [{"name": name, "state": "done"}]
        ),
        what="the final Processing state",
    )
    assert world.pg.execute(
        """SELECT r.radio,e.freq_hz FROM radio.recording r JOIN radio.event e ON e.recording_id=r.id
           WHERE r.uid=%s AND e.freq_hz=%s""",
        (uid, VOICE_HZ),
    ).fetchone() == ("a-live", VOICE_HZ)
    assert (bench.folder.recordings / f"{name}.sigmf-data").is_file()


def test_pending_import_survives_restart(bench: Bench, world: World, postgres) -> None:
    _, dsn = postgres
    bench.env["AIRSWEEPER_LIVE_DSN_FILE"] = str(bench.root / "absent")
    service = bench.start()
    bench.tune("a", VOICE_HZ)
    name = bench.begin("a", 2)
    assert bench.ended(name)["processing"] == [{"name": name, "state": "waiting for import"}]
    service.terminate()
    service.wait(timeout=10)
    assert not world.pg.execute("SELECT uid FROM radio.recording").fetchall()
    bench.env["AIRSWEEPER_LIVE_DSN_FILE"] = str(dsn)
    bench.start()
    until(
        lambda: bench.recording(name)["processing"][0]["state"] == "done", what="import on restart"
    )
    assert world.pg.execute(
        "SELECT setup->'capture'->>'pass_name' FROM radio.recording"
    ).fetchall() == [(name,)]
