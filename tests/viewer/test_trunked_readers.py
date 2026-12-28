"""Checked synthetic control channels reach the Trunked viewer without fixture metadata."""

from tests.test_listen_trunked_readers import read_frames
from tests.viewer.data.trunked import install, recording
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up
from tests.viewer.test_trunked import ask

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_reader_parties_and_grants(world: World) -> None:
    made = recording("ex-checked-control")
    for mode in ("mpt", "smartnet"):
        made.rows.extend(("messages", row) for row in read_frames(world.folder, mode))
    install(world.pg, world.folder, made, replica=True)
    catch_up(world)
    client = world.browser()

    mpt = {"system": "MPT 1327"}
    groups = ask(client, "summary", view="groups", **mpt)["rows"]
    assert {r["who"]["value"] for r in groups} == {"8191", "7/19"}
    handsets = ask(client, "summary", view="handsets", **mpt)["rows"]
    assert {r["who"]["value"] for r in handsets} >= {"3/24", "3/25", "7/20"}
    pairs = ask(client, "summary", view="pairs", **mpt)["rows"]
    assert {(r["from"]["value"], r["to"]["value"]) for r in pairs} == {
        ("3/24", "8191"),
        ("3/26", "7/19"),
        ("3/27", "7/20"),
    }

    items = ask(client, "items", system="SmartNet", view="timeline")["items"]
    assert sum(item["activity"] == "grant" for item in items) == 3
    assert any(item["activity"] == "control" for item in items)
