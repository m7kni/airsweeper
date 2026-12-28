"""Invented catalogue rows and unit vectors only. No media or model is needed."""

from uuid import UUID

from airsweeper import cli
from airsweeper.viewer import migrate
from airsweeper.viewer.db import Database
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import on

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

SPACE = "waveform-v1:" + "a" * 64
OTHER = "waveform-v1:" + "b" * 64
KEY = "c" * 64


def catalogue(db: World) -> None:
    # Three recordings share a full event key, not an item identity.
    for n in range(1, 4):
        recording = UUID(int=n)
        db.pg.execute(
            """INSERT INTO viewer_derived.unknown_signal
            (recording,key,t,family,freq_hz,bandwidth_hz,seconds)
            VALUES (%s,%s,now(),%s,100000000,12000,0.25)""",
            (recording, KEY, UUID(int=4)),
        )
        db.pg.execute(
            """WITH s AS (INSERT INTO viewer_derived.clip_set
            (recording,plan,ordinal,seal,state,attempt) VALUES (%s,'example',%s,'old','available',1)
            RETURNING id) INSERT INTO viewer_derived.clip
            (set_id,key,first,samples,centre_hz,width_hz,rate_hz,stored,scale,start,bytes,
            sha256,meta_sha256,state,seen) SELECT id,'cut',0,12000,100000000,24000,48000,
            12000,1,now(),48000,%s,'meta','available',1 FROM s""",
            (recording, n, str(n) * 64),
        )


def test_waveform_migration(world: World) -> None:
    pg = world.pg
    assert pg.execute(
        "SELECT to_regclass('viewer_derived.signal_embedding') IS NOT NULL"
    ).fetchone() == (True,)
    pg.execute("""DROP TABLE viewer_derived.signal_embedding;
        DELETE FROM viewer_derived.migration WHERE name='0093_waveform-embeddings'""")
    catalogue(world)
    client = world.browser()
    assert client.get("/readyz").status_code == 503
    assert cli.main(["viewer", "migrate", "--config", str(world.config)]) == cli.OK
    assert migrate.migrate(world.settings) == []
    assert client.get("/readyz").status_code == 200
    assert pg.execute(
        "SELECT recording FROM viewer_derived.unknown_signal ORDER BY recording"
    ).fetchall() == [(UUID(int=i),) for i in range(1, 4)]


def test_waveform_cache(world: World) -> None:
    from airsweeper.viewer import waveform_cache as cache

    catalogue(world)
    pg = world.pg
    source = UUID(int=1)
    vectors = [[1.0, 0.0], [0.0, 1.0], [0.8, 0.6]]

    async def exercise(db: Database) -> None:
        assert not await cache.pending(db, None)
        batch = await cache.pending(db, SPACE)
        assert {t.recording for t in batch} == {UUID(int=i) for i in range(1, 4)}
        async with db.edit() as conn:
            for t in batch:
                n = t.recording.int
                assert await cache.store(conn, t, str(n) * 64, vectors[n - 1] + [0.0] * 130)
        assert not await cache.pending(db, SPACE)
        assert len(await cache.pending(db, OTHER)) == 3
        async with db.read() as conn:
            assert not await cache.neighbours(conn, source, KEY, None)
            assert not await cache.neighbours(conn, source, KEY, OTHER)
            hits = await cache.neighbours(conn, source, KEY, SPACE)
            assert [(h.recording, h.key, h.clip_hash) for h in hits] == [
                (UUID(int=i), KEY, str(i) * 64) for i in (3, 2)
            ]
        pg.execute("UPDATE viewer_derived.clip SET state='missing' WHERE sha256=%s", ("3" * 64,))
        async with db.read() as conn:
            assert [h.recording for h in await cache.neighbours(conn, source, KEY, SPACE)] == [
                UUID(int=2)
            ]
        pg.execute("UPDATE viewer_derived.clip_set SET seal='new' WHERE ordinal=1")
        stale = next(t for t in batch if t.recording == source)
        async with db.edit() as conn:
            assert not await cache.store(conn, stale, "1" * 64, [1.0] + [0.0] * 131)
        async with db.read() as conn:
            assert not await cache.neighbours(conn, source, KEY, SPACE)
        new = next(t for t in await cache.pending(db, SPACE) if t.recording == source)
        async with db.edit() as conn:
            assert await cache.store(conn, new, None, None)
        assert new not in await cache.pending(db, SPACE)
        pg.execute("UPDATE viewer_derived.signal_embedding SET tried=now()-interval '2 days'")
        assert new in await cache.pending(db, SPACE)
        pg.execute("DELETE FROM viewer_derived.clip_set WHERE ordinal=2")
        pg.execute("DELETE FROM viewer_derived.unknown_signal WHERE recording=%s", (UUID(int=3),))
        assert pg.execute(
            "SELECT recording,vec FROM viewer_derived.signal_embedding"
        ).fetchall() == [(source, None)]
        async with db.edit() as conn:
            await cache.purge(conn)
        assert pg.execute("SELECT count(*) FROM viewer_derived.signal_embedding").fetchone() == (0,)
        assert pg.execute("SELECT count(*) FROM viewer_derived.clip_set").fetchone() == (2,)

    on(world, exercise)
