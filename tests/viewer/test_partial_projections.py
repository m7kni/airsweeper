"""Keep uncertain fields on their own event, even beside a checked copy."""

import pytest

from airsweeper import cli
from airsweeper.synth import paging
from tests.viewer.data import Recording, calls
from tests.viewer.test_alerts import enable, inbox, preview
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_refresh import catch_up, load
from tests.viewer.test_trunked import ask

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_partial_is_not_a_grant(world: World) -> None:
    made = Recording("grants", "EX-T", calls.SIX, calls.CHANNEL)
    grant = {"grant": True, "channel": 7}
    made.add(
        "messages", "dmr", 1, passed=None, decoded=grant, partial_decode={"reason": "truncated"}
    )
    made.heard("dmr", 2, channel=1, decoded=grant)
    load(world, made)
    catch_up(world)
    client = world.browser()
    rows = ask(client, "items", activity="grant")["items"]
    assert [row["freq_hz"] for row in rows] == [made.centre + 12_500]
    assert ask(client, "summary", view="frames", activity="grant")["events"] == 1


def test_partial_stays_separate(world: World) -> None:
    made = Recording("pages", "EX-T", calls.SIX, calls.CHANNEL)
    page = {"address": paging.DIGITS, "locator": "EX-Place"}
    made.add(
        "messages",
        "pocsag",
        1,
        passed=False,
        decoded=page,
        partial_decode={"reason": "check_failed"},
    )
    made.heard("pocsag", 1, frequency_hz=made.centre + 200, decoded=page)
    load(world, made)
    # An edit makes even a control frame searchable. It must not promote its location.
    keys = [key for (key,) in world.pg.execute("SELECT event_key FROM radio.event")]
    change(world.browser(), "tag", True, *keys, tag="Keep")
    catch_up(world)
    assert world.pg.execute("""SELECT e.checked,s.place,t.best FROM radio.event e
        JOIN viewer_derived.search_item s ON s.event=e.id
        LEFT JOIN viewer_derived.tuning t ON t.event=e.id ORDER BY e.freq_hz""").fetchall() == [
        ("failed", None, None),
        ("passed", "EX-Place", None),
    ]


@pytest.mark.parametrize("when", ["match", "protocol", "pause"])
def test_partial_never_affects_alerts(world: World, when: str) -> None:
    client = world.browser()
    rule = {"name": "Pages", "when": when, "minutes": 1, "search": {"q": "kind:frame"}}
    enable(client, 0, **rule)
    made = Recording("alerts", "EX-T", calls.SIX, calls.CHANNEL)
    page = {"address": paging.DIGITS}
    made.add(
        "messages", "pocsag", 1, passed=None, decoded=page, partial_decode={"reason": "repeat_only"}
    )
    made.heard("pocsag", 90, decoded=page)
    load(world, made)
    catch_up(world)
    preview(client, rule, int(when != "pause"))
    unread = inbox(client)["Pages"]["unread"]
    if when == "pause":
        assert unread is None
    else:
        [(key,)] = world.pg.execute("SELECT event_key FROM radio.event WHERE checked='passed'")
        assert [item["key"] for item in unread["items"]] == [key]


def test_partial_projection_upgrade(world: World) -> None:
    made = Recording("upgrade", "EX-T", calls.SIX, calls.CHANNEL)
    page = {"address": paging.DIGITS, "locator": "EX-Place"}
    grant = {"grant": True, "channel": 7}
    for mode, second, data in (("pocsag", 1, page), ("dmr", 2, grant)):
        made.add(
            "messages",
            mode,
            second,
            passed=False,
            decoded=data,
            partial_decode={"reason": "check_failed"},
        )
        made.heard(mode, second, frequency_hz=made.centre + 200, decoded=data)
    load(world, made)
    pg = world.pg
    # Recreate the old projections by hiding the marker during refresh only.
    # The load stamp must not change when the worker sees the marker again.
    pg.execute("UPDATE radio.event SET fields=fields-'partial_decode' WHERE checked='failed'")
    keys = [key for (key,) in pg.execute("SELECT event_key FROM radio.event")]
    client = world.browser()
    change(client, "tag", True, *keys, tag="Keep")
    catch_up(world)
    pg.execute("""UPDATE radio.event SET fields=fields ||
        '{"partial_decode":{"reason":"check_failed"}}'::jsonb WHERE checked='failed'""")
    pg.execute("DELETE FROM viewer_derived.migration WHERE name='0101_partial-projections'")

    def cached():
        return pg.execute("""SELECT
            (SELECT count(*) FROM viewer_derived.search_item WHERE place='EX-Place'),
            (SELECT count(*) FROM viewer_derived.tuning),
            (SELECT sum(n) FROM viewer_derived.trunked_hour WHERE activity='grant'),
            (SELECT sum(n) FROM viewer_derived.trunked_channel)""").fetchone()

    assert cached() == (2, 2, 2, 2)
    for _ in range(2):
        assert cli.main(["viewer", "migrate", "--config", str(world.config)]) == cli.OK
        catch_up(world)
        assert cached() == (1, 0, 1, 1)
        assert ask(client, "summary", view="overview")["frames"] == 1
