"""Compare both pages' answers for a survey with and without original samples."""

from contextlib import closing

import numpy as np
from starlette.testclient import TestClient

from airsweeper import cli
from airsweeper.catalogue import Catalogue
from airsweeper.storage import Folder, remove
from airsweeper.synth.scene import mix, write_scene
from airsweeper.web.app import create_app
from tests.test_program import CONFIG, data, finish
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["data", "world"]


def survey(folder: Folder) -> None:
    """An analysed carrier without samples, noise and a failed visit."""
    centre, rate = 434_000_000, 500_000
    noise = mix([], centre, rate, 2, np.random.default_rng(8))
    write_scene(folder.recordings, "noise", noise, centre, rate)
    finish(folder)
    broken = write_scene(folder.recordings, "broken", noise, centre + rate, rate)
    with closing(Catalogue(folder.catalogue)) as db:
        (carrier,) = db.rows("SELECT id FROM recording WHERE name='scene'")
        remove(folder, db, carrier[0])
        failed = db.add_recording(broken, (folder.recordings / broken.file).stat().st_size)
        with db.transaction():
            db.db.execute(
                "UPDATE recording SET state='failed',error='private fault' WHERE id=?", (failed,)
            )
        (folder.recordings / broken.file).unlink()


def test_republish_sweep(world: World, data: Folder) -> None:
    finish(data)
    client = world.browser()
    root = "/api/v1/sweep"

    def publish():
        args = ["viewer", "import-sweep", str(data.root), "--config", str(world.config)]
        assert cli.main(args) == 0
        return client.get(root).json()["snapshot"]

    first = publish()
    with closing(Catalogue(data.catalogue)) as db:
        with db.transaction():
            db.db.execute(
                """INSERT INTO evidence(observation,detector,version,facts,error)
                SELECT min(id),'pocsag',1,'{}','TimeoutError' FROM observation"""
            )
        changed = publish()
        assert changed["id"] != first["id"]
        with db.transaction():
            db.db.execute("DELETE FROM evidence WHERE detector='pocsag' AND error='TimeoutError'")
    assert publish() == first, "default sweep still shows the withdrawn fault"
    assert client.get(root, params={"snapshot": changed["id"]}).json()["snapshot"] == changed
    assert world.pg.execute("SELECT count(*) FROM viewer_derived.sweep").fetchone() == (2,)


def test_sweep_sources(world: World, data: Folder) -> None:
    survey(data)
    with TestClient(
        create_app(data, CONFIG), "http://localhost", client=("127.0.0.1", 50000)
    ) as old:
        visits = old.get("/api/recordings").json()["recordings"]
        carrier = old.get("/api/signals?type=carrier").json()["signals"][0]
        heard = old.get(f"/api/signals/{carrier['id']}").json()["observations"]
    assert [r["state"] for r in visits] == ["removed", "done", "failed"]
    assert heard[0]["recording"] == visits[0]["id"] and not heard[0]["samples_kept"]
    args = ["viewer", "import-sweep", str(data.root), "--config", str(world.config)]
    assert cli.main(args) == 0
    client = world.browser()
    snapshot = client.get("/api/v1/sweep").json()["snapshot"]["id"]
    base = f"/api/v1/sweep/{snapshot}"
    response = client.get(f"{base}/sources")
    assert "private fault" not in response.text and "sigmf" not in response.text
    rows = response.json()["sources"]
    for row, expected in zip(rows, visits, strict=True):
        for key in ("centre_hz", "radio", "state", "observations", "rate_hz", "usable_hz"):
            assert row[key] == expected[key]
    assert [r["samples_present"] for r in rows] == [False, True, False]
    assert rows[1]["observations"] == rows[2]["observations"] == 0
    found = client.get(f"{base}/signals?kind=carrier").json()["signals"][0]
    url = f"{base}/signals/{found['key']}"
    history = client.get(url).json()["visits"]
    assert history[0]["recording"] == rows[0]["recording"]
    origin = f"{base}/sources/{history[0]['recording']}"
    details = client.get(origin).json()
    assert details["source"] == rows[0]
    assert [(r["peak"], r["hz"]) for r in details["peaks"] if r["signal"] == found["key"]] == [
        (str(o["id"]), o["centre_hz"]) for o in heard
    ]
    assert client.get(f"{base}/sources/4").status_code == 404
    assert cli.main(args) == 0
    assert client.get(f"{base}/sources").json()["sources"] == rows
    assert client.get(origin).json() == details
    assert client.get(url).json()["visits"] == history
    assert world.pg.execute("SELECT count(*) FROM viewer_derived.sweep_source").fetchone() == (3,)
