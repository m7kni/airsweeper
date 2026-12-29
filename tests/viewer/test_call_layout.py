"""Call layout upgrades on disposable ordinary and monthly search copies."""

import asyncio
from itertools import product

import psycopg
import pytest

from airsweeper import listen_search
from airsweeper.harvest import evidence, replica
from airsweeper.viewer import migrate

pytest_plugins = ["tests.test_listen_search"]
_REASON = "accepted_without_observations"


def _old_copy(pg, monthly):
    with pg.transaction():
        migrate.apply(pg, "radio", only=[n for n in migrate._scripts("radio") if n < "0100"])
        if monthly:
            replica._dedicated(pg)
            evidence.migrate(pg)
            pg.execute("CALL radio.install_monthly()")
    pg.execute("SET search_path=radio,public")


def _event(pg):
    pg.execute("INSERT INTO recording(uid,path,start) VALUES(gen_random_uuid(),'example',now())")
    pg.execute("INSERT INTO decoder(name,version) VALUES('example','1')")
    return pg.execute("""INSERT INTO event(t,freq_hz,uid,event_key_bytes,recording_id,decoder_id,kind,checked)
        SELECT now(),100000,gen_random_uuid(),decode(repeat('ab',32),'hex'),r.id,d.id,'call','none'
        FROM recording r CROSS JOIN decoder d RETURNING id""").fetchone()[0]


@pytest.mark.parametrize("monthly", [False, True])
def test_populated_call_layout_requires_reload(postgres, monthly):
    pg, _ = postgres
    _old_copy(pg, monthly)
    event = _event(pg)
    pg.execute("INSERT INTO call(event_id,status) VALUES(%s,'unknown')", (event,))
    before = dict(pg.execute("SELECT name,checksum FROM migration"))
    with pytest.raises(ValueError, match="reload"):
        listen_search.initialise(pg)
    assert dict(pg.execute("SELECT name,checksum FROM migration")) == before
    assert pg.execute("SELECT * FROM call").fetchall() == [
        (event, "unknown", None, None, None, None)
    ]


@pytest.mark.parametrize("monthly", [False, True])
def test_empty_call_layout_accepts_only_complete_states(postgres, monthly):
    pg, _ = postgres
    _old_copy(pg, monthly)
    initialise = replica.initialise if monthly else listen_search.initialise
    initialise(pg)
    event = _event(pg)
    insert = """INSERT INTO call(event_id,status,observed_encrypted,observed_available,historical_reason,restricted)
        VALUES(%s,'unknown',%s,%s,%s,false)"""
    for encrypted, available, reason in product(
        (None, False, True), (None, False, True), (None, _REASON, "other")
    ):
        row = event, encrypted, available, reason
        if (reason is None and None not in (encrypted, available)) or (
            reason == _REASON and encrypted is available is None
        ):
            pg.execute(insert, row)
            assert (
                pg.execute(
                    "SELECT event_id,observed_encrypted,observed_available,historical_reason FROM call"
                ).fetchone()
                == row
            )
            pg.execute("DELETE FROM call")
        else:
            with pytest.raises(psycopg.errors.CheckViolation):
                pg.execute(insert, row)
    with pytest.raises(psycopg.errors.NotNullViolation):
        pg.execute(
            "INSERT INTO call(event_id,status,historical_reason) VALUES(%s,'unknown',%s)",
            (event, _REASON),
        )
    pg.execute("""INSERT INTO encrypted_copy(recording,event_key,status,encrypted)
        SELECT r.uid,e.event_key,'unknown',false FROM recording r JOIN event e ON e.recording_id=r.id""")
    pg.execute(insert, (event, False, True, None))
    initialise(pg)
    assert pg.execute("""SELECT observed_encrypted,observed_available,encrypted,status
        FROM call JOIN event ON event.id=call.event_id""").fetchone() == (
        False,
        True,
        True,
        "encrypted-skip",
    )


def test_mixed_call_layout_survives_restart(postgres):
    pg, dsn = postgres
    listen_search.initialise(pg)
    event = _event(pg)
    old = pg.execute("""INSERT INTO event(t,freq_hz,uid,event_key_bytes,recording_id,decoder_id,kind,checked,encrypted)
        SELECT t,freq_hz,gen_random_uuid(),decode(repeat('cd',32),'hex'),recording_id,decoder_id,kind,checked,true
        FROM event RETURNING id""").fetchone()[0]
    pg.execute(
        """INSERT INTO call(event_id,status,observed_encrypted,observed_available,restricted,historical_reason)
        VALUES (%s,'unknown',false,true,false,NULL),(%s,'unknown',NULL,NULL,true,%s)""",
        (event, old, _REASON),
    )
    listen_search.initialise(pg)
    assert asyncio.run(_verify(dsn))
    assert pg.execute(
        """SELECT event_id=%s,observed_encrypted,observed_available,restricted,historical_reason
        FROM call ORDER BY event_id""",
        (event,),
    ).fetchall() == [(True, False, True, False, None), (False, None, None, True, _REASON)]


async def _verify(dsn):
    async with await psycopg.AsyncConnection.connect(dsn.read_text()) as conn:
        return await migrate.verify(conn, editing=False)


@pytest.mark.parametrize(
    "damage",
    [
        "DROP COLUMN observed_encrypted",
        "ALTER COLUMN observed_available SET DEFAULT false",
        "ALTER COLUMN restricted DROP NOT NULL",
        "DROP CONSTRAINT call_observations, ADD CONSTRAINT call_observations CHECK (true)",
    ],
)
def test_incomplete_call_layout_blocks_loader_and_viewer(postgres, damage):
    pg, dsn = postgres
    listen_search.initialise(pg)
    pg.execute(f"ALTER TABLE radio.call {damage}")
    with pytest.raises(ValueError, match="reload"):
        listen_search.initialise(pg)

    with pytest.raises(ValueError, match="reload"):
        asyncio.run(_verify(dsn))
