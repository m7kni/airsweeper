"""Compare the recording page and immutable viewer snapshots on the same spectra."""

import sqlite3
from contextlib import closing

from starlette.testclient import TestClient

from airsweeper.storage import Folder, survey_path
from airsweeper.synth.scene import Placement
from airsweeper.viewer.import_sweep import main
from airsweeper.web.app import create_app
from tests.helpers import record, tone
from tests.test_program import CONFIG, finish
from tests.test_web import HERE
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def scene(folder: Folder) -> None:
    folder.make()
    for n in range(8):
        placed = [Placement(tone(), 433_300_000, -8.0)]
        record(folder.recordings, placed, seed=n, name=f"visit{n}")[1].close()
    for n in range(3):
        record(
            folder.recordings,
            [],
            seed=50 + n,
            centre_hz=436_000_000 if n < 2 else 439_000_000,
            name=f"noise{n}",
        )[1].close()
    finish(folder)


def test_quiet(world: World) -> None:
    folder = Folder(world.folder / "survey")
    scene(folder)
    client = world.browser()

    def publish() -> list[dict]:
        assert main([str(folder.root), "--config", str(world.config)]) == 0
        snapshot = client.get("/api/v1/sweep").json()["snapshot"]["id"]
        rows = client.get(f"/api/v1/sweep/{snapshot}/quiet").raise_for_status().json()["quiet"]
        return [r["report"] for r in rows]

    faint, quiet, one = publish()
    assert (faint["answer"], faint["recordings"]) == ("faint signal", 8)
    (peak,) = faint["faint"]
    assert peak["low_hz"] <= 433_300_000 <= peak["high_hz"]
    assert (quiet["answer"], quiet["recordings"], quiet["faint"]) == ("quiet", 2, [])
    assert (one["answer"], one["recordings"]) == ("not enough data", 1)
    with (
        closing(sqlite3.connect(folder.catalogue)) as db,
        TestClient(create_app(folder, CONFIG), base_url="http://localhost", client=HERE) as old,
    ):
        for name, report in (("visit0", faint), ("noise0", quiet), ("noise2", one)):
            (rid,) = db.execute("SELECT id FROM recording WHERE name=?", (name,)).fetchone()
            answer = old.get(f"/api/quiet/{rid}").raise_for_status().json()
            assert {k: report[k] for k in ("recordings", "verdict", "faint")} == answer
            assert all(report[k] is not None for k in ("carrier_db", "steady_db", "burst_db"))
        db.execute("UPDATE recording SET state='failed' WHERE name='noise0'")
        db.execute(
            "UPDATE analysis SET errors='[\"fault\"]' WHERE recording=(SELECT id FROM recording WHERE name='visit0')"
        )
        db.commit()
    survey_path(folder.root, "noise2").unlink()
    incomplete, failed, missing = publish()
    assert incomplete["recordings"] == 7 and incomplete["expected"] == 8
    assert failed["recordings"] == 1 and failed["expected"] == 2
    assert missing["recordings"] == 0 and missing["steady_db"] is None
    assert all(r["answer"] == "not enough data" for r in (incomplete, failed, missing))

    # Two successful jobs with no detections and no spectra still prove nothing.
    with closing(sqlite3.connect(folder.catalogue)) as db:
        db.execute("UPDATE recording SET state='done' WHERE name='noise0'")
        db.commit()
    for name in ("noise0", "noise1"):
        survey_path(folder.root, name).unlink()
    _, absent, _ = publish()
    assert absent["answer"] == "not enough data"
    assert absent["recordings"] == 0 and absent["expected"] == 2
    assert absent["verdict"] is None and absent["faint"] == []
