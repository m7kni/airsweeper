"""Search filters across refreshes of an invented recording."""

from tests.viewer import data
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_refresh import catch_up, follow_edits, load
from tests.viewer.test_search import NOON, everything, total

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_search_state(world: World) -> None:
    made = data.Recording("states", "EX-Receiver-1", NOON, data.TRUNKED)
    for second in (1, 2):
        made.heard("example", second, decoded={"text": f"Example {second}"})
    for second in (3, 4):
        made.add("calls", "dmr", second, seconds=1, status="ok", slot=1, code="CC 7")
    load(world, made)
    first, nested, call, other = [
        key for (key,) in world.pg.execute("SELECT event_key FROM radio.event ORDER BY t")
    ]
    world.pg.execute(
        """UPDATE radio.event SET fields='{"protected":true}' WHERE event_key=%s""", (first,)
    )
    world.pg.execute(
        """UPDATE radio.event SET fields='{"decoded":{"protected":true}}' WHERE event_key=%s""",
        (nested,),
    )
    catch_up(world)
    assert world.pg.execute("SELECT sum(events) FROM radio.recording_activity").fetchone() == (4,)
    client = world.browser()

    def matches(query: str) -> set[str]:
        keys = {row["key"] for row in everything(client, q=query)}
        assert total(client, q=query) == {"count": len(keys), "state": "exact", "after": None}
        return keys

    def stored() -> dict[str, bool]:
        return dict(
            world.pg.execute(
                """SELECT e.event_key,s.encrypted FROM viewer_derived.search_item s
                JOIN radio.event e ON e.id=s.event"""
            )
        )

    assert matches("encrypted:yes") == {first, nested}
    assert matches("encrypted:no") == {call, other}
    assert stored() == {first: True, nested: True, call: False, other: False}
    world.pg.execute(
        """UPDATE radio.call SET status='encrypted voice'
        WHERE event_id=(SELECT id FROM radio.event WHERE event_key=%s)""",
        (call,),
    )
    assert matches("dmr encrypted:yes") == {call}
    assert matches("dmr encrypted:no") == {other}
    change(client, "favourite", True, call)
    follow_edits(world)
    assert stored() == {first: True, nested: True, call: True, other: False}
    assert matches("encrypted:yes") == {first, nested, call}
    assert matches("encrypted:no") == {other}
