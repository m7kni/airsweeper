"""Compare the survey page and the viewer on the same invented catalogue."""

from contextlib import closing
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from airsweeper import config, web
from airsweeper.catalogue import Catalogue
from airsweeper.storage import Folder
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement
from airsweeper.viewer.import_sweep import import_sweep, main, signal_key
from tests.helpers import record
from tests.test_program import finish
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def survey(path: Path) -> Folder:
    folder = Folder(path)
    folder.make()
    placed = [
        Placement(generators()["carrier"], hz, 25) for hz in (432700000, 433200000, 433400000)
    ]
    record(folder.recordings, placed, 2.0)[1].close()
    finish(folder)
    # Give two peaks the same catalogue group. The third stays ungrouped.
    with closing(Catalogue(folder.catalogue)) as source, source.db as db:
        db.execute("UPDATE signal SET type=NULL,certainty=0,unknown_group=NULL")
        db.execute("DELETE FROM unknown_group")
        db.execute("""INSERT INTO unknown_group(id,signature,size)
            SELECT 7,measurements,2 FROM observation WHERE measurements IS NOT NULL LIMIT 1""")
        db.execute("UPDATE signal SET unknown_group=7 WHERE centre_hz < 433300000")
    return folder


def test_survey_groups(world: World) -> None:
    folder = survey(world.folder / "survey")
    with TestClient(
        web.create_app(folder, config.Config()),
        base_url="http://localhost",
        client=("127.0.0.1", 50000),
    ) as old:
        answer = old.get("/api/groups").raise_for_status().json()
        (group,) = answer["groups"]
        assert (answer["total"], answer["ungrouped"], group["size"]) == (1, 1, 2)
    snapshot = import_sweep(world.pg, folder)
    assert import_sweep(world.pg, folder) == snapshot

    # A changed group alone invalidates the snapshot. Discard the entire bad import.
    with closing(Catalogue(folder.catalogue)) as source, source.db as db:
        db.execute("UPDATE unknown_group SET size=3")
    with pytest.raises(SystemExit) as failure:
        main([str(folder.root), "--config", str(world.config)])
    assert failure.value.code == 1
    assert world.pg.execute("SELECT id FROM viewer_derived.sweep").fetchall() == [(snapshot,)]
    folder.catalogue.unlink()
    assert world.pg.execute(
        "SELECT ungrouped FROM viewer_derived.survey_group_set WHERE sweep=%s", (snapshot,)
    ).fetchall() == [(answer["ungrouped"],)]
    assert world.pg.execute(
        "SELECT number,signature,size FROM viewer_derived.survey_group WHERE sweep=%s", (snapshot,)
    ).fetchall() == [(group["id"], group["signature"], group["size"])]
    members = world.pg.execute(
        "SELECT number,signal FROM viewer_derived.survey_member WHERE sweep=%s", (snapshot,)
    )
    assert set(members) == {
        (group["id"], signal_key(snapshot, row["id"])) for row in group["signals"]
    }
