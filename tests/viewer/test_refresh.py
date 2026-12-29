"""Summaries against direct counts, through loads, reloads, removals and edits. All rows are invented."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from airsweeper import listen_feed, listen_search, listen_store
from airsweeper.harvest import cluster, mark_copies, move
from airsweeper.viewer import refresh, worker
from airsweeper.viewer.db import Database
from airsweeper.viewer.edits import backup, store
from airsweeper.viewer.refresh import search_items
from tests.test_harvest_move_pg import half_finished, run_queue
from tests.viewer import data
from tests.viewer.data import servers
from tests.viewer.test_edits import World, change, digest, nine, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

HOUR = timedelta(hours=1)
TABLES = ("channel", "party_hour", "pair_hour", "search_item")


def on(world: World, work: Callable) -> Any:
    async def go() -> Any:
        db = Database(world.settings.read_dsn, world.settings.edit_dsn)
        await db.open()
        try:
            return await work(db)
        finally:
            await db.close()

    return asyncio.run(go())


def catch_up(world: World) -> None:
    assert on(world, lambda db: refresh.refresh(db, 60))


def follow_edits(world: World) -> None:
    on(world, search_items._follow_edits)


def faint() -> data.Recording:
    """Weak energy beside one clear unknown signal, in the hour of another recording."""
    made = data.Recording(
        "faint", "EX-Receiver-2", datetime(2025, 10, 26, 3, tzinfo=UTC), data.SENSOR
    )
    for i in range(7):
        kind = {"timing": "energy" if i < 5 else "window", "snr_db": 3.0, "duration_s": 0.5}
        made.add("observations", "unknown", 60 + i * 500, i % 2, width_hz=9000, **kind)
    made.add("observations", "unknown", 100, snr_db=25.0, duration_s=0.5)
    return made


def frames_for_many() -> data.Recording:
    """Items that name several senders or groups, a network address, and one radio twice."""
    made = data.Recording(
        "many", "EX-Receiver-1", datetime(2025, 10, 26, 5, tzinfo=UTC), data.TRUNKED
    )

    def heard(second: float, *parties: tuple[str, str, str]) -> None:
        names = [{"role": r, "scheme": s, "value": v} for r, s, v in parties]
        made.heard("example", second, decoded={"type": "state"}, parties=names)

    radio, group = ("sender", "dmr-radio", "EX-1"), ("group", "dmr-group", "EX-TG1")
    heard(1, radio, group)
    heard(2, radio, group, ("group", "dmr-group", "EX-TG2"))
    heard(3, radio, ("sender", "dmr-radio", "EX-2"), group)
    heard(4, radio, group, ("sender", "ip", "192.0.2.1"), ("receiver", "ip", "192.0.2.2"))
    heard(5, radio, ("source", "dmr-radio", "EX-1"), group)
    heard(6, radio, ("receiver", "dmr-radio", "EX-1"))
    heard(7, ("source", "callsign", "EX-3"), ("destination", "callsign", "EX-4"))
    return made


def load(world: World, recording: data.Recording, version: str = "1") -> None:
    """Load or replace one recording as a harvest does."""
    path = world.folder / f"{recording.name}-{version}.db"
    if not path.exists():
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, recording.rows, recording.source)
    listen_search.sync(
        world.pg,
        path,
        owner=digest("owner " + recording.name),
        part="events",
        digest=digest(recording.name + version),
    )


def remove(world: World, name: str) -> None:
    """Take a recording out, as reverting a release move does."""
    world.pg.execute(
        """DELETE FROM radio.recording WHERE id=
        (SELECT recording_id FROM radio.harvest_source WHERE source=%s)""",
        (digest("owner " + name),),
    )


@pytest.fixture
def evening_in(world: World) -> list[data.Recording]:
    made = [*data.recordings(), faint(), frames_for_many()]
    for recording in made:
        load(world, recording)
    return made


def rows(world: World, table: str) -> list[tuple]:
    """What a summary says, without the numbers that differ between two copies."""
    party = "(SELECT concat(scheme,'|',value) FROM viewer_derived.identity WHERE id={})"
    columns = {
        "channel": "*",
        "party_hour": f"recording,hour,{party.format('identity')},role,kind,events,first_t,last_t",
        "pair_hour": f"""recording,hour,{party.format("sender")},{party.format("receiver")},kind,events,
            first_t,last_t""",
        "search_item": """recording,uid,t,freq_hz,kind,protocol,checked,encrypted,text,transcript,
            identities,names,tags,note,title,place""",
    }[table]
    found = world.pg.execute(f"SELECT {columns} FROM viewer_derived.{table} s").fetchall()
    return sorted(found, key=repr)


def direct(world: World) -> dict[str, list[tuple]]:
    """The same, counted here from every single item and not in SQL."""
    items = world.pg.execute(
        """SELECT e.id,r.uid,e.t,e.freq_hz,coalesce(p.name,''),e.kind::text,e.snr_db
        FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        LEFT JOIN radio.protocol p ON p.id=e.protocol_id"""
    ).fetchall()
    who = defaultdict(set)
    for number, role, scheme, value in world.pg.execute(
        """SELECT event_id,role,scheme,value FROM radio.event_party
        JOIN radio.party ON id=party_id"""
    ):
        who[number].add((role, scheme, value))
    channel, party, pair = defaultdict(list), defaultdict(list), defaultdict(list)
    for number, recording, t, freq, protocol, kind, snr in items:
        hour = t.replace(minute=0, second=0, microsecond=0)
        channel[freq, protocol, kind].append((t, snr))
        for role, scheme, value in who[number]:
            party[recording, hour, f"{scheme}|{value}", role, kind].append(t)
        for network in (True, False):
            here = {one for one in who[number] if (one[1] == "ip") == network}
            senders = {f"{s}|{v}" for role, s, v in here if role in ("sender", "source")}
            others = {
                f"{s}|{v}" for role, s, v in here if role in ("group", "receiver", "destination")
            }
            if len(senders) == len(others) == 1 and senders != others:
                pair[recording, hour, *senders, *others, kind].append(t)
    best = lambda found: max((snr for _, snr in found if snr is not None), default=None)
    return {
        "channel": sorted(
            (
                (*key, len(v), min(v)[0], max(t for t, _ in v), best(v))
                for key, v in channel.items()
            ),
            key=repr,
        ),
        "party_hour": sorted(((*k, len(v), min(v), max(v)) for k, v in party.items()), key=repr),
        "pair_hour": sorted(((*k, len(v), min(v), max(v)) for k, v in pair.items()), key=repr),
    }


def check(world: World) -> None:
    for table, expected in direct(world).items():
        assert expected, table
        assert rows(world, table) == expected, table
    worth = world.pg.execute(
        """SELECT r.uid,e.uid FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        JOIN radio.protocol p ON p.id=e.protocol_id
        WHERE e.kind IN ('call','message') OR e.kind='signal' AND p.name<>'unknown'"""
    ).fetchall()
    assert sorted(row[:2] for row in rows(world, "search_item")) == sorted(worth)


def versions(world: World) -> dict[str, dict]:
    """Which transaction wrote each row, by recording. A row that was left alone keeps its own."""
    return {
        projection: {
            key: sorted(written)
            for key, written in world.pg.execute(
                f"SELECT {key},array_agg(xmin::text||ctid::text) FROM viewer_derived.{table} GROUP BY 1"
            )
        }
        # Compare the physical rows, not the role and direction views.
        for projection, table, key in zip(
            TABLES,
            ("channel", "identity_hour", "met_hour", "search_item"),
            ("freq_hz", *["recording"] * 3),
            strict=True,
        )
    }


def get(client: Any, path: str, status: int = 200, **params: Any) -> dict[str, Any]:
    params = {k: v.isoformat() if isinstance(v, datetime) else v for k, v in params.items()}
    reply = client.get(f"/api/v1/summary/{path}", params=params)
    assert reply.status_code == status, reply.text
    return reply.json()


WHOLE: dict[str, Any] = {
    "from": datetime(2025, 10, 25, 22, tzinfo=UTC),
    "to": datetime(2025, 10, 26, 7, tzinfo=UTC),
}


def test_counts_equal_a_direct_count(world: World, evening_in: list) -> None:
    items = world.pg.execute(
        """SELECT date_trunc('hour',e.t),e.kind::text,p.name,r.radio,e.checked::text,e.encrypted
        FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        JOIN radio.protocol p ON p.id=e.protocol_id"""
    ).fetchall()
    client = world.browser()
    spans = [WHOLE] + [
        {"from": WHOLE["from"] + n * HOUR, "to": WHOLE["from"] + (n + 1) * HOUR} for n in range(9)
    ]
    empty = 0
    for span in spans:
        inside = [row for row in items if span["from"] <= row[0] < span["to"]]
        found = get(client, "counts", **span)
        assert found["events"] == len(inside)
        assert found["encrypted"] == sum(row[5] for row in inside)
        for place, (facet, name) in enumerate(
            (
                ("kinds", "kind"),
                ("types", "type"),
                ("receivers", "receiver"),
                ("checks", "checked"),
            ),
            1,
        ):
            assert {r[name]: r["events"] for r in found[facet]} == Counter(r[place] for r in inside)
        hours = {(h["hour"], k): n for h in found["hours"] for k, n in h["kinds"].items()}
        assert hours == Counter((f"{r[0]:%Y-%m-%dT%H:%M:%S.%fZ}", r[1]) for r in inside)
        assert found["loading"] is False
        empty += not inside
    assert 0 < empty < len(spans)  # both busy and quiet hours were asked for


def test_faint_bursts_are_apart(world: World, evening_in: list) -> None:
    hour = datetime(2025, 10, 26, 3, tzinfo=UTC)
    found = get(world.browser(), "counts", **{"from": hour, "to": hour + HOUR})
    assert found["faint"] == {
        "bursts": 5,
        "windows": 2,
        "hours": [
            {
                "hour": "2025-10-26T03:00:00.000000Z",
                "receiver": "EX-Receiver-2",
                "bursts": 5,
                "windows": 2,
            }
        ],
    }
    assert {row["kind"]: row["events"] for row in found["kinds"]}["signal"] == 13 + 1


def test_every_table_equals_a_direct_count(world: World, evening_in: list) -> None:
    catch_up(world)
    check(world)
    pairs = [row for row in rows(world, "pair_hour") if row[1].hour == 5]
    assert {row[2:4]: row[5] for row in pairs} == {
        ("dmr-radio|EX-1", "dmr-group|EX-TG1"): 3,
        ("ip|192.0.2.1", "ip|192.0.2.2"): 1,
        ("callsign|EX-3", "callsign|EX-4"): 1,
    }


def test_workbench_uses_only_current_groups(world: World) -> None:
    made = frames_for_many()
    load(world, made)
    world.pg.execute("ALTER ROLE example_read SET lock_timeout='300ms'")
    client = world.browser()
    target = f"/api/v1/recordings/{made.source['uid'][:32]}/overlay"

    def view(mode: str = "density", first: float = 0, stop: float = 3600) -> list:
        reply = client.get(
            target,
            params={
                "low": made.centre - 1000,
                "high": made.centre + 1000,
                "first": first,
                "stop": stop,
                "mode": mode,
            },
        )
        assert reply.status_code == 200, reply.text
        rows = reply.json()
        return sorted(rows["cells"]) if mode == "density" else rows["items"]

    direct = view()
    cut = view("density", 2, 5)
    items = view("items", 2, 5)
    assert direct == [[32, 0, 7]]
    assert len(items) == 3 and sum(cell[2] for cell in cut) == 3
    catch_up(world)
    # Even a cold, inaccessible events table must not hold up a fresh density plot.
    with world.pg.transaction():
        world.pg.execute("LOCK radio.event IN ACCESS EXCLUSIVE MODE")
        assert view() == direct
        assert view("density", 2, 5) == cut
    assert view("items", 2, 5) == items

    made.rows = made.rows[:1]
    load(world, made, "2")
    assert view() == [[32, 0, 1]]  # load committed before the worker
    catch_up(world)
    assert view() == [[32, 0, 1]]


def test_a_table_that_may_not_be_read_is_not_empty(world: World, evening_in: list) -> None:
    """A missing right must show, and not look like no faint bursts or no loading."""
    client = world.browser()
    for table, path in (("burst_activity", "counts"), ("harvest_source", "channels")):
        world.pg.execute(f"REVOKE SELECT ON radio.{table} FROM example_read".encode())
        reply = client.get(
            f"/api/v1/summary/{path}", params={k: v.isoformat() for k, v in WHOLE.items()}
        )
        assert reply.status_code >= 500, path
        world.pg.execute(f"GRANT SELECT ON radio.{table} TO example_read".encode())
        get(client, path, **WHOLE)


def test_a_second_refresh_changes_nothing(world: World, evening_in: list) -> None:
    catch_up(world)
    before = versions(world)
    catch_up(world)
    assert versions(world) == before


def test_refresh_dependencies_wait_for_search(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.load("first", ("Example one", 1))
    refresh.discover()

    async def broken(conn: Any, recording: UUID) -> None:
        raise ValueError

    def loaded() -> dict[str, tuple]:
        return {
            step: (stamp, retry)
            for step, stamp, retry in world.pg.execute(
                "SELECT step,stamp,retry FROM viewer_derived.loaded"
            )
        }

    readers = {
        "receptions",
        "text-coverage",
        "meaning-passages-v2",
        "tag_rules_v3",
        "watch_follows",
    }
    with monkeypatch.context() as patch:
        patch.setitem(refresh._STEPS, "search", broken)
        catch_up(world)
        before = loaded()
        assert before["search"][1] and before["parties"][0]
        assert readers.isdisjoint(before), "search readers ran before search recovered"
        catch_up(world)  # a deferred upstream must not spin or count its readers as current
        assert loaded() == before
        assert not world.pg.execute(
            "SELECT step FROM viewer_derived.refreshed WHERE step=ANY(%s)", (list(readers),)
        ).fetchall()
    world.pg.execute("UPDATE viewer_derived.loaded SET retry=now() WHERE step='search'")
    catch_up(world)
    after = loaded()
    assert all(after[name] == (after["search"][0], None) for name in readers)


def test_refresh_dependencies_reset_chain(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.load("first", ("Example one", 1))
    refresh.discover()
    monkeypatch.setattr(refresh, "_STEPS", refresh._STEPS.copy())
    monkeypatch.setattr(refresh, "_DEPENDS", refresh._DEPENDS.copy())
    order = []

    @refresh.step("a", depends=("b",))
    async def leaf(conn: Any, recording: UUID) -> None:
        order.append("a")

    @refresh.step("b", depends=("search",))
    async def middle(conn: Any, recording: UUID) -> None:
        order.append("b")

    catch_up(world)
    assert order == ["b", "a"]
    world.pg.execute("DELETE FROM viewer_derived.loaded WHERE step='search'")
    catch_up(world)
    catch_up(world)
    assert order == ["b", "a", "b", "a"]
    remove(world, "first")
    catch_up(world)
    assert order[-2:] == ["b", "a"] and len(order) == 6


@pytest.mark.parametrize("dependency", ["missing", "cycle"])
def test_refresh_rejects_invalid_dependencies(
    world: World, monkeypatch: pytest.MonkeyPatch, dependency: str
) -> None:
    refresh.discover()
    monkeypatch.setattr(refresh, "_STEPS", refresh._STEPS.copy())
    monkeypatch.setattr(refresh, "_DEPENDS", refresh._DEPENDS.copy())

    @refresh.step("cycle", depends=(dependency,))
    async def invalid(conn: Any, recording: UUID) -> None:
        pytest.fail("Invalid graph must be rejected before refresh starts")

    with pytest.raises(ValueError, match=dependency):
        catch_up(world)


def test_idle_refresh_reads_each_load_once(world: World) -> None:
    world.load("first", ("Example one", 1))
    world.load("second", ("Example two", 2))
    catch_up(world)
    # Count rows read from the loader, including reads by separate transactions.
    world.pg.execute("""ALTER TABLE radio.batch RENAME TO batches;
        CREATE SEQUENCE radio.visits;
        CREATE VIEW radio.batch AS SELECT * FROM radio.batches WHERE nextval('radio.visits')>0;
        GRANT SELECT ON radio.batch TO example_edit;
        GRANT USAGE ON SEQUENCE radio.visits TO example_edit""")
    catch_up(world)
    assert world.pg.execute("SELECT last_value FROM radio.visits").fetchone() == (2,)


def test_replace_remove_and_add_again(world: World, evening_in: list) -> None:
    catch_up(world)
    first, before = {table: rows(world, table) for table in TABLES}, versions(world)
    trunk = next(one for one in evening_in if one.name == "trunk")
    uid = UUID(hex=trunk.source["uid"][:32])

    def others() -> dict[str, dict]:
        now = versions(world)
        return {t: {k: v for k, v in now[t].items() if k != uid} for t in TABLES[1:]}

    alone = {t: {k: v for k, v in before[t].items() if k != uid} for t in TABLES[1:]}
    half = data.Recording(
        trunk.name, trunk.receiver, trunk.start, trunk.centre, rows=trunk.rows[::2]
    )
    load(world, half, "2")
    catch_up(world)
    check(world)
    assert others() == alone
    assert rows(world, "party_hour") != first["party_hour"]

    remove(world, "trunk")
    catch_up(world)
    check(world)
    assert others() == alone
    for table in TABLES[1:]:
        assert uid not in versions(world)[table]

    load(world, trunk, "1")  # the same bytes as at first
    catch_up(world)
    check(world)
    assert others() == alone
    assert {table: rows(world, table) for table in TABLES} == first


def test_a_rebuilt_copy_with_the_same_numbers(world: World, evening_in: list) -> None:
    catch_up(world)
    first = {table: rows(world, table) for table in TABLES}
    world.pg.execute("DROP SCHEMA radio CASCADE")
    client = world.browser()
    assert get(client, "channels", 503)["error"]["code"] == "no_copy"
    assert on(world, refresh.refresh) is False
    world.pg.execute("CREATE SCHEMA radio")
    world.build()
    for recording in reversed(evening_in[1:]):
        load(world, recording)
    assert get(client, "pairs", **WHOLE)["loading"] is True
    catch_up(world)
    check(world)
    load(world, evening_in[0])
    catch_up(world)
    assert {table: rows(world, table) for table in TABLES} == first
    joined = world.pg.execute(
        """SELECT count(*) FROM viewer_derived.search_item s JOIN radio.recording r ON r.uid=s.recording
        JOIN radio.event e ON e.recording_id=r.id AND e.uid=s.uid AND e.id=s.event"""
    ).fetchone()
    assert joined == (len(first["search_item"]),)


def test_a_release_move_and_its_return(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The optional loudness probe is not part of the search extra.
    monkeypatch.setattr(listen_feed, "_quiet", lambda name, root: False)
    dsn = tmp_path / "local"
    args, _, _ = half_finished(world.pg, dsn, tmp_path)
    settings = json.loads(Path(args[0]).read_bytes())
    prior = tmp_path / "prior"
    prior.write_text(json.dumps({**settings, "release": "old"}))
    client = world.browser()
    cluster.command([str(prior), "load"])
    catch_up(world)

    def calls() -> tuple[int, int]:
        counted = sum(row[3] for row in rows(world, "channel") if row[2] == "call")
        return counted, sum(row[4] == "call" for row in rows(world, "search_item"))

    def loading() -> bool:
        return get(client, "channels")["loading"]

    assert calls() == (1, 1)
    assert loading()  # one recording of the queue was never finished
    move.command(["stage", *args, "--rerun", "observe"])
    run_queue(args)
    catch_up(world)
    assert calls() == (1, 1)
    move.command(["accept", args[0]])
    assert loading()
    catch_up(world)
    world.pg.execute("GRANT SELECT ON ALL TABLES IN SCHEMA radio TO example_read")
    assert not loading()  # nobody will load the rest of the old queue
    assert calls() == (2, 2)
    assert rows(world, "channel") == direct(world)["channel"]
    move.command(["revert", args[0]])
    catch_up(world)
    assert calls() == (1, 1)
    assert rows(world, "channel") == direct(world)["channel"]


def test_neither_waits_for_the_other(world: World, evening_in: list) -> None:
    """A refresh runs while a load is open, and a load runs while a refresh is open."""
    first, second = evening_in[:2]
    with world.pg.transaction():
        world.pg.execute("SELECT pg_advisory_xact_lock(119323301)")
        load(world, first, "2")
        catch_up(world)  # sees the copy as it was before
    assert get(world.browser(), "pairs", **WHOLE)["loading"] is True
    catch_up(world)
    check(world)

    def open_refresh(conn: Any) -> Any:
        async def go() -> None:
            assert await refresh.alone(conn)
            for rebuild in refresh._STEPS.values():
                await rebuild(conn, UUID(hex=second.source["uid"][:32]))
            for rebuild in refresh._WHOLE.values():
                await rebuild(conn)
            world.pg.execute("SET lock_timeout='1s'")
            load(world, second, "2")

        return go()

    world.run(open_refresh)
    catch_up(world)
    check(world)


def test_an_edit_does_not_wait_for_a_long_refresh(
    world: World, evening_in: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    catch_up(world)
    [(key,)] = world.pg.execute(
        "SELECT event_key FROM radio.event WHERE kind='frame' ORDER BY id LIMIT 1"
    )
    client = world.browser()
    inner, took = refresh._STEPS["parties"], []

    async def long(conn: Any, recording: UUID) -> None:
        await inner(conn, recording)
        if not took:
            change(client, "tag", True, key, tag="quickly")
            change(client, "name", "Newcomer", subject="dmr-radio::EX-101")
            begun = time.monotonic()
            db = Database(world.settings.read_dsn, world.settings.edit_dsn)
            await db.open()
            await asyncio.wait_for(search_items._follow_edits(db), 5)
            await db.close()
            took.append(time.monotonic() - begun)
            assert find(world, "quickly") == ["frame"] and find(world, "newcomer")

    monkeypatch.setitem(refresh._STEPS, "parties", long)
    load(world, next(one for one in evening_in if one.name == "trunk"), "2")
    catch_up(world)
    assert took and took[0] < 2


def test_a_load_in_the_middle_of_a_refresh(
    world: World, evening_in: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    catch_up(world)
    trunk = next(one for one in evening_in if one.name == "trunk")
    half = data.Recording(
        trunk.name, trunk.receiver, trunk.start, trunk.centre, rows=trunk.rows[::2]
    )
    remove(world, "trunk")
    load(world, trunk)
    inner, did = refresh._STEPS["parties"], []

    async def interrupted(conn: Any, recording: UUID) -> None:
        await inner(conn, recording)
        if not did:
            did.append(recording)
            load(world, half, "2")

    monkeypatch.setitem(refresh._STEPS, "parties", interrupted)
    catch_up(world)
    assert did
    check(world)


def test_one_bad_recording_does_not_stop_the_others(
    world: World,
    evening_in: list,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    bad = UUID(hex=evening_in[4].source["uid"][:32])  # the newest but one
    inner = refresh._STEPS["parties"]

    async def broken(conn: Any, recording: UUID) -> None:
        if recording == bad:
            raise ValueError("EX-secret")
        await inner(conn, recording)

    monkeypatch.setitem(refresh._STEPS, "parties", broken)
    catch_up(world)
    said = capfd.readouterr().err
    assert "parties failed (ValueError)" in said and "EX-secret" not in said
    done = {row[0] for row in rows(world, "party_hour")}
    assert done == {row[0] for row in direct(world)["party_hour"]} - {bad}
    client = world.browser()
    behind = get(client, "pairs", **WHOLE)
    assert (behind["loading"], behind["refreshed"]) == (True, None)  # it never matched
    assert get(client, "channels")["loading"] is False
    monkeypatch.setitem(refresh._STEPS, "parties", inner)
    world.pg.execute("UPDATE viewer_derived.loaded SET retry=now()")
    catch_up(world)
    check(world)
    assert get(client, "pairs", **WHOLE)["loading"] is False


def test_a_new_step_is_one_new_file(world: World, evening_in: list, tmp_path: Path) -> None:
    catch_up(world)
    folder = tmp_path / "steps"
    folder.mkdir()
    (folder / "example_step.py").write_text(
        """from airsweeper.viewer import refresh

@refresh.step("example")
async def _example(conn, recording):
    await conn.execute("DELETE FROM viewer_derived.example WHERE recording=%s", (recording,))
    await conn.execute(
        "INSERT INTO viewer_derived.example SELECT uid FROM radio.recording WHERE uid=%s", (recording,))
"""
    )
    world.pg.execute(
        """CREATE TABLE viewer_derived.example(recording uuid);
        ALTER TABLE viewer_derived.example OWNER TO example_edit"""
    )
    refresh.__path__.append(str(folder))
    try:
        catch_up(world)
        found = "SELECT count(*) FROM viewer_derived.example"
        assert world.pg.execute(found).fetchone() == (len(evening_in),)
        remove(world, "trunk")
        catch_up(world)
        assert world.pg.execute(found).fetchone() == (len(evening_in) - 1,)
    finally:
        refresh.__path__.remove(str(folder))
        refresh._STEPS.pop("example", None)
        sys.modules.pop("airsweeper.viewer.refresh.example_step", None)


def find(world: World, words: str, field: str = "") -> list[str]:
    """The text of the items that a word search finds, through the index and joined as it must be."""
    names = (
        (field,)
        if field
        else ("text", "transcript", "identities", "names", "tags", "note", "title")
    )
    where = " OR ".join(f"s.{name} &&& %(words)s" for name in names)
    found = world.pg.execute(
        f"""SELECT coalesce(s.text,s.transcript,s.kind) FROM viewer_derived.search_item s
        JOIN radio.recording r ON r.uid=s.recording
        JOIN radio.event e ON e.recording_id=r.id AND e.uid=s.uid WHERE {where}""",
        {"words": words},
    ).fetchall()
    return sorted(text for (text,) in found)


@pytest.fixture
def running(world: World) -> Iterator[None]:
    context = multiprocessing.get_context("spawn")
    process = context.Process(target=worker.main, args=(world.settings,))
    process.start()
    yield
    process.kill()
    process.join(20)


def soon(true: Callable[[], bool], seconds: float) -> float:
    begun = time.monotonic()
    while not true():
        assert time.monotonic() - begun < seconds, "it took too long"
        time.sleep(0.05)
    return time.monotonic() - begun


def test_new_words_are_found_within_five_seconds(
    world: World, evening_in: list, running: None
) -> None:
    client = world.browser()
    soon(lambda: get(client, "pairs", **WHOLE)["loading"] is False, 60)
    [(key,)] = world.pg.execute(
        """SELECT event_key FROM radio.event e JOIN radio.document d ON d.event_id=e.id
        WHERE d.text='Loaded late 3'"""
    )
    change(client, "tag", True, key, tag="Wrong turn")
    took = [soon(lambda: find(world, "turn") == ["Loaded late 3"], 5)]
    change(client, "note", "ask the harbour master", key)
    took.append(soon(lambda: find(world, "master") == ["Loaded late 3"], 5))
    change(client, "name", "Lighthouse", subject="dmr-radio::EX-150")
    copies = sorted(f"Heard twice {i}" for i in range(3) for _ in range(2))
    took.append(soon(lambda: find(world, "lighthouse") == copies, 5))
    change(client, "name", None, subject="dmr-radio::EX-150", was="Lighthouse")
    took.append(soon(lambda: find(world, "lighthouse") == [], 5))
    print("seconds:", [round(one, 1) for one in took])


def test_words_come_from_every_part(world: World, evening_in: list) -> None:
    catch_up(world)
    assert find(world, "late", "text") == [f"Loaded late {i}" for i in range(7)]
    assert len(find(world, "EX-TG7", "identities")) == 104 + 1  # the group on another system
    assert len(find(world, "EX-10", "identities")) == 1  # and not EX-101
    assert len(find(world, "pocsag", "title")) == 330
    assert not world.pg.execute(
        "SELECT FROM viewer_derived.search_item WHERE encrypted AND (text IS NOT NULL OR transcript IS NOT NULL)"
    ).fetchall()


def test_a_frame_has_a_row_only_while_it_has_an_edit(world: World, evening_in: list) -> None:
    catch_up(world)
    keys = [
        key
        for (key,) in world.pg.execute(
            """(SELECT event_key FROM radio.event WHERE kind='frame' ORDER BY id LIMIT 1) UNION ALL
            (SELECT event_key FROM radio.event WHERE kind='signal' ORDER BY id LIMIT 1)"""
        )
    ]
    client = world.browser()
    made = change(client, "tag", True, *keys, tag="odd")
    follow_edits(world)
    assert find(world, "odd") == ["frame", "signal"]
    for recording in evening_in:  # a reload keeps them
        load(world, recording, "2")
    catch_up(world)
    assert find(world, "odd") == ["frame", "signal"]
    client.post(f"/api/v1/changes/{made['id']}/undo", json={})
    follow_edits(world)
    check(world)
    client.post(f"/api/v1/changes/{made['id']}/redo", json={})
    follow_edits(world)
    assert find(world, "odd") == ["frame", "signal"]
    change(client, "tag", None, *keys, tag="odd")
    follow_edits(world)
    check(world)
    change(client, "favourite", True, keys[0])
    follow_edits(world)
    assert len(rows(world, "search_item")) == 1 + len(
        [row for row in rows(world, "search_item") if row[4] != "frame"]
    )


def test_an_edit_follows_an_item_that_moved(world: World) -> None:
    keys = nine(world)
    client = world.browser()
    change(client, "note", "mine", keys[1])
    catch_up(world)
    follow_edits(world)
    assert find(world, "mine") == ["invented 1"]
    world.load("nine", *((f"invented {n}", n + 0.05) for n in range(9)), version="2")
    catch_up(world)
    from airsweeper.viewer.edits import items

    world.run(items.relink)
    follow_edits(world)
    assert find(world, "mine") == ["invented 1"]
    [link] = [
        row for row in client.get("/api/v1/changes").json()["changes"] if row["source"] == "worker"
    ]
    client.post(f"/api/v1/changes/{link['id']}/undo", json={})
    follow_edits(world)
    assert find(world, "mine") == []


def test_names_reach_many_rows_in_batches(
    world: World, evening_in: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(search_items, "BATCH", 10)
    client = world.browser()
    change(client, "name", "Tower crew", subject="dmr-group::EX-TG7")
    change(client, "name", "Stranger", subject="dmr-group:EX-network:EX-TG8")
    change(client, "name", "Not heard yet", subject="dmr-radio::EX-999")
    catch_up(world)
    follow_edits(world)
    assert len(find(world, "crew")) == 104
    assert find(world, "stranger") == []
    change(client, "name", "Harbour crew", subject="dmr-group::EX-TG7", was="Tower crew")
    follow_edits(world)
    assert (len(find(world, "harbour crew")), find(world, "tower crew")) == (104, [])
    span = {**WHOLE, "identity": "dmr-group::EX-TG7"}
    [shown] = get(client, "identities", 200, **span)["identities"]
    assert shown["identity"]["name"] == "Harbour crew"


def test_a_transcript_without_a_new_load(world: World, evening_in: list) -> None:
    catch_up(world)
    [(call,)] = world.pg.execute(
        "SELECT id FROM radio.event WHERE kind='call' AND NOT encrypted ORDER BY id LIMIT 1"
    ).fetchall()
    look = lambda: on(world, search_items.transcripts)
    world.pg.execute(
        """INSERT INTO radio.document(event_id,part,t,freq_hz,text,text_hash)
        SELECT id,'transcript',t,freq_hz,'bring the paper lantern',md5('1')::uuid
        FROM radio.event WHERE id=%s""",
        (call,),
    )
    look()
    assert find(world, "lantern") == ["bring the paper lantern"]
    pending = world.pg.execute(
        """SELECT step FROM viewer_derived.loaded WHERE stamp IS NULL AND recording=(
        SELECT r.uid FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id WHERE e.id=%s)""",
        (call,),
    )
    assert {step for (step,) in pending} == {
        "receptions",
        "text-coverage",
        "meaning-passages-v2",
        "tag_rules_v3",
        "watch_follows",
    }
    catch_up(world)
    before = versions(world)
    look()
    assert versions(world) == before
    world.pg.execute(
        "UPDATE radio.document SET text='bring the red flag',text_hash=md5('2')::uuid WHERE event_id=%s",
        (call,),
    )
    look()
    assert (find(world, "lantern"), find(world, "flag")) == ([], ["bring the red flag"])
    world.pg.execute("DELETE FROM radio.document WHERE event_id=%s", (call,))
    look()
    assert find(world, "flag") == []


def test_restored_edits_replace_the_ones_in_the_rows(world: World) -> None:
    keys = nine(world)
    client = world.browser()
    change(client, "note", "older", keys[0])
    dsn = world.settings.edit_dsn
    saved = backup.write(dsn, world.folder)
    change(client, "note", "newer", keys[1])
    catch_up(world)
    follow_edits(world)
    assert (find(world, "older"), find(world, "newer")) == (["invented 0"], ["invented 1"])
    world.pg.execute("DROP SCHEMA viewer CASCADE")
    backup.restore(dsn, saved)
    change(world.browser(), "note", "other", keys[2])  # so the numbers are as high as before
    follow_edits(world)
    catch_up(world)
    assert find(world, "newer") == []
    assert (find(world, "older"), find(world, "other")) == (["invented 0"], ["invented 2"])


def undo(client: Any, made: dict[str, Any]) -> None:
    reply = client.post(f"/api/v1/changes/{made['id']}/undo", json={})
    assert reply.status_code < 300, reply.text


@pytest.mark.parametrize("place", ["_items", "_names"])
def test_an_undo_in_the_middle_of_a_look_at_the_edits(
    world: World, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    keys = nine(world)
    client = world.browser()
    first = change(client, "tag", True, keys[0], tag="early")
    second = change(client, "tag", True, keys[1], tag="meanwhile")
    catch_up(world)
    follow_edits(world)
    assert (find(world, "early"), find(world, "meanwhile")) == (["invented 0"], ["invented 1"])
    undo(client, first)
    inner, did = getattr(search_items, place), []

    async def interrupted(*given: Any) -> None:
        await inner(*given)
        if not did:
            did.append(place)
            undo(client, second)
            change(client, "tag", True, keys[2], tag="newer")

    monkeypatch.setattr(search_items, place, interrupted)
    follow_edits(world)
    follow_edits(world)
    assert did
    assert (find(world, "early"), find(world, "meanwhile")) == ([], [])
    assert find(world, "newer") == ["invented 2"]


def restore(world: World, saved: Path) -> None:
    world.pg.execute("DROP SCHEMA viewer CASCADE")
    backup.restore(world.settings.edit_dsn, saved)
    with world.pg.transaction():
        world.pg.execute("GRANT USAGE ON SCHEMA viewer TO example_read")
        world.pg.execute("GRANT SELECT ON ALL TABLES IN SCHEMA viewer TO example_read")


@pytest.mark.parametrize("notice", [follow_edits, catch_up])
def test_names_go_when_a_backup_without_edits_is_restored(
    world: World, evening_in: list, notice: Callable[[World], None]
) -> None:
    saved = backup.write(world.settings.edit_dsn, world.folder)
    client = world.browser()
    group = "dmr-group::EX-TG7"
    change(client, "name", "Tower crew", subject=group)
    catch_up(world)
    follow_edits(world)
    assert find(world, "crew")

    def shown() -> list[str | None]:
        found = get(client, "identities", 200, **WHOLE, identity=group)["identities"]
        pairs = get(client, "pairs", 200, **WHOLE, identity=group)["pairs"]
        return [found[0]["identity"]["name"], *{row["to"]["name"] for row in pairs}]

    assert set(shown()) == {"Tower crew"}
    restore(world, saved)
    assert set(shown()) == {None}  # also before the worker has looked
    load(world, next(one for one in evening_in if one.name == "trunk"), "2")
    notice(world)
    kept = "SELECT count(*) FROM viewer_derived.identity WHERE name IS NOT NULL"
    assert world.pg.execute(kept).fetchone() == (0,)
    catch_up(world)
    assert find(world, "crew") == []
    check(world)


@pytest.mark.parametrize("again", [False, True])
def test_a_restore_that_takes_back_only_an_undo(world: World, again: bool) -> None:
    keys = nine(world)
    client = world.browser()
    first = change(client, "tag", True, keys[0], tag="early")
    second = change(client, "tag", True, keys[1], tag="later")
    saved = backup.write(world.settings.edit_dsn, world.folder)
    undo(client, first)
    catch_up(world)
    follow_edits(world)
    assert (find(world, "early"), find(world, "later")) == ([], ["invented 1"])
    restore(world, saved)
    if again:  # another undo gets the number of the one that is no longer there
        undo(client, second)
    follow_edits(world)
    catch_up(world)
    assert find(world, "early") == ["invented 0"]
    assert find(world, "later") == ([] if again else ["invented 1"])


def test_an_edited_recording_goes_before_it_was_read(world: World, evening_in: list) -> None:
    [(key,)] = world.pg.execute(
        """SELECT event_key FROM radio.event e JOIN radio.harvest_source h USING(recording_id)
        WHERE h.source=%s AND e.kind='message' ORDER BY id LIMIT 1""",
        (digest("owner late"),),
    )
    change(world.browser(), "tag", True, key, tag="soon gone")
    follow_edits(world)
    assert len(rows(world, "search_item")) == 1
    remove(world, "late")
    catch_up(world)
    check(world)


def test_a_load_while_a_step_fails_is_not_put_aside(
    world: World, evening_in: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    trunk = next(one for one in evening_in if one.name == "trunk")
    inner, did = refresh._STEPS["parties"], []

    async def broken(conn: Any, recording: UUID) -> None:
        if recording == UUID(hex=trunk.source["uid"][:32]) and not did:
            did.append(recording)
            load(world, trunk, "2")
            raise ValueError
        await inner(conn, recording)

    monkeypatch.setitem(refresh._STEPS, "parties", broken)
    catch_up(world)
    assert did
    check(world)


def test_identities_and_pairs_by_day(world: World, evening_in: list) -> None:
    catch_up(world)
    client = world.browser()
    london = ZoneInfo("Europe/London")
    told = Counter(
        (t.astimezone(london).date().isoformat(), f"{scheme}::{value}", role, kind)
        for t, scheme, value, role, kind in world.pg.execute(
            """SELECT e.t,p.scheme,p.value,x.role,e.kind::text FROM radio.event e
            JOIN radio.event_party x ON x.event_id=e.id JOIN radio.party p ON p.id=x.party_id"""
        )
    )

    def by_day(**more: str) -> dict[tuple, int]:
        found = get(client, "identities", **WHOLE, days="Europe/London", limit=1000, **more)
        return {
            (row["day"], row["identity"]["id"], use["role"], use["kind"]): use["events"]
            for row in found["identities"]
            for use in row["uses"]
        }

    assert by_day() == told
    assert len({day for day, *_ in told}) == 2
    group = "dmr-group::EX-TG7"
    assert by_day(identity=group) == {key: n for key, n in told.items() if key[1] == group}
    found = get(client, "identities", **WHOLE)
    assert (found["more"], found["loading"], found["refreshed"][-1]) == (False, False, "Z")

    pairs = get(client, "pairs", **WHOLE, limit=3)
    assert pairs["more"] is True and len(pairs["pairs"]) == 3
    busiest = pairs["pairs"][0]
    assert (busiest["from"]["scheme"], busiest["to"]["value"]) == ("dmr-radio", "EX-TG8")
    assert (busiest["events"], busiest["calls"]) == (34, 5)
    alone = get(client, "pairs", **WHOLE, identity="dmr-radio::EX-101")["pairs"]
    assert [(row["to"]["value"], row["events"]) for row in alone] == [("EX-TG8", 34)]

    band = get(client, "channels", low=data.PAGER, high=data.PAGER + 12_500)["channels"]
    assert [row["freq_hz"] for row in band] == [data.PAGER]


@pytest.mark.parametrize(
    ("path", "change", "code"),
    [
        ("counts", {"from": "2025-01-01T00:30Z"}, "bad_time"),
        ("counts", {"from": "2025-01-01T00:00"}, "bad_time"),
        ("counts", {"from": "0001-01-01T00:00+14:00"}, "bad_time"),
        ("counts", {"from": "2025-01-03T00:00Z"}, "bad_time"),
        ("pairs", {"days": "../../etc/passwd"}, "bad_zone"),
        ("pairs", {"days": "Europe"}, "bad_zone"),
        ("pairs", {"identity": "EX-101"}, "bad_identity"),
        ("identities", {"identity": quote("a:b:c")}, "bad_identity"),
        ("identities", {"identity": "dmr-radio:net:EX-101"}, "no_network"),
        ("identities", {"limit": "0"}, "bad_number"),
        ("channels", {"low": "-1"}, "bad_number"),
    ],
)
def test_refused_questions(world: World, path: str, change: dict, code: str) -> None:
    asked = {"from": "2025-01-01T00:00Z", "to": "2025-01-02T00:00Z"} | change
    assert get(world.browser(), path, 400, **asked)["error"]["code"] == code


def test_a_copy_without_the_loaders_counts(evening: str, tmp_path: Path) -> None:
    """ "listen sync" makes no counts by recording, so they come from the items."""
    from starlette.testclient import TestClient

    from airsweeper.config import load as read
    from airsweeper.viewer import create_app
    from airsweeper.viewer.settings import resolve

    (tmp_path / "read.dsn").write_text(evening)
    (tmp_path / "read.dsn").chmod(0o600)
    (tmp_path / "viewer.toml").write_text("[viewer]\nread_dsn_file='read.dsn'\n")
    settings = resolve(read(tmp_path / "viewer.toml").viewer, tmp_path)
    with (
        TestClient(create_app(settings), "http://localhost") as client,
        servers.connect(evening) as pg,
    ):
        found = get(client, "counts", **WHOLE)
        assert pg.execute("SELECT count(*) FROM radio.event").fetchone() == (found["events"],)
        assert found["loading"] is False
        assert get(client, "pairs", 503, **WHOLE)["error"]["code"] == "not_migrated"


def test_only_the_store_writes_edits() -> None:
    """The rows follow the history of edits/store.py, so another writer would not be noticed."""
    folder = Path(store.__file__).parents[1]
    words = (
        "INTO viewer.edit(",
        "UPDATE viewer.edit",
        "FROM viewer.edit WHERE kind=",
        "DELETE FROM viewer.edit",
    )
    writers = {
        path.name
        for path in folder.rglob("*.py")
        if any(word in path.read_text() for word in (words[0], words[1], words[3]))
    }
    assert writers == {"store.py"}


def test_a_call_marked_as_a_copy_of_an_encrypted_one(world: World) -> None:
    """The viewer follows the correction without a new load, and offers no audio for the call."""
    made = data.Recording(
        "twice", "EX-Receiver-1", datetime(2025, 10, 26, 7, tzinfo=UTC), data.TRUNKED
    )
    pair: dict[str, Any] = {"source": "EX-1", "destination": "EX-2", "slot": 1, "seconds": 5.0}
    for shift, encrypted in ((0, True), (400, None), (12_500, None)):
        status = "encrypted-skip" if encrypted else "audio"
        made.add("calls", "dmr", 10, status=status, encrypted=encrypted, **pair)
        made.rows[-1][1]["frequency_hz"] += shift
    load(world, made)
    world.pg.execute("UPDATE radio.call SET mp3='/invented/one.mp3' WHERE status='audio'")
    world.pg.execute(
        """INSERT INTO radio.document(event_id,part,t,freq_hz,text,text_hash)
        SELECT id,'transcript',t,freq_hz,'the paper lantern',md5('1')::uuid
        FROM radio.event WHERE NOT encrypted"""
    )
    catch_up(world)
    keys = [
        key for (key,) in world.pg.execute("SELECT event_key FROM radio.event ORDER BY freq_hz")
    ]
    client = world.browser()

    def said() -> list[str]:
        replies = [client.get(f"/api/v1/items/{key}/audio") for key in keys]
        return [reply.json()["error"]["code"] for reply in replies]

    first = said()
    assert first[0] == "encrypted" and "encrypted" not in first[1:]
    assert len(find(world, "lantern")) == 2
    [(uid, calls)] = mark_copies.correct(world.pg, apply=True).items()
    assert (len(calls), said()) == (1, ["encrypted", "encrypted", first[2]])
    catch_up(world)
    assert len(find(world, "lantern")) == 1
    mark_copies.correct(world.pg, apply=True, undo=True, recording=uid)
    catch_up(world)
    assert (said(), len(find(world, "lantern"))) == (first, 2)
